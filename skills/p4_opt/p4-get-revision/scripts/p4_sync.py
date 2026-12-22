"""Tagged P4 transport, recoverable file errors, and complete per-run reports."""

import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import file_holders


GROUPS = {
    "busy": "文件被占用",
    "writable": "P4 拒绝覆盖本地可写文件",
    "new": "本次新增待 Resolve",
    "history": "历史遗留待 Resolve",
    "other": "其他文件错误或无法定位的异常",
}


def p4(directory, command, *args, workspace=None, on_message=None):
    """Consume the entire stream, even if a single file failed partway through."""
    argv = ["p4", "-ztag", "-Mj"]
    if workspace:
        argv.extend(["-c", workspace])
    argv.extend([command, *args])
    errors = []
    handled = False
    with subprocess.Popen(
        argv, cwd=directory, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    ) as process:
        for raw in process.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                row = None
            if not isinstance(row, dict):
                row = {"severity": 3, "data": line}
            severity = int(row.get("severity", 0))
            error = severity >= 3 or (row.get("code") == "error" and not severity)
            if "data" not in row and not error:
                yield row
                continue
            message = str(row.get("data", line)).strip()
            if on_message and on_message(row, message):
                handled = True
            elif command == "resolve" and "-n" in args and (
                "no file(s) to resolve" in message.lower()
                or (not error and str(row.get("generic")) == "17")
            ):
                handled = True
            elif error:
                errors.append(message)
            else:
                print(message, file=sys.stderr if severity >= 2 else sys.stdout)
    if errors or (process.returncode and not handled):
        detail = "\n".join(errors) or f"退出码 {process.returncode}"
        raise RuntimeError(f"p4 {command} 执行失败\n{detail}")


def key(path):
    return os.path.normcase(os.path.normpath(path))


def exact(path):
    """Escape literal local filenames. Never accept a range or tree wildcard."""
    if not path or "..." in path or any(c in path for c in "\0\r\n\ufffd"):
        raise ValueError(f"无法安全定位单个文件 {path!r}")
    if path.startswith("//"):
        if any(c in path for c in "@#*") or len(path.split("/")) < 4:
            raise ValueError(f"不是单个 P4 文件 {path!r}")
        return path
    if not Path(path).is_absolute():
        raise ValueError(f"文件路径不是绝对路径 {path!r}")
    return path.translate(str.maketrans({"%": "%25", "@": "%40", "#": "%23", "*": "%2A"}))


WRITABLE = re.compile(r"can(?:not|'t) clobber writable file|无法覆盖可写文件", re.I)
BUSY = re.compile(
    r"used by another process|in use by|sharing violation|lock violation|"
    r"being used by|file (?:is )?(?:busy|locked|in use)|resource busy|"
    r"user.mapped section open|winerror (?:32|33)\b|另一个(?:程序|进程)正在使用|"
    r"进程无法访问|文件被占用|另一个进程已锁定|用户映射区域", re.I,
)
DENIED = re.compile(r"access (?:is )?denied|permission denied|拒绝访问|访问被拒绝", re.I)
CONFLICT = re.compile(
    r"must (?:first )?resolve\b|needs? (?:to be )?resolv(?:e|ed|ing)\b|"
    r"opened.*(?:can't|cannot) be updated|can't (?:sync|update).*opened|需要解决冲突", re.I,
)
# A rename error can contain both a temporary source and the actual destination.
PATH_START = re.compile(r"(?:^|[\s:('\"=])((?:[a-zA-Z]:[\\/]|\\\\|/)[^\r\n]*)")


def message_path(message):
    part = re.split(r"\s+(?:to|->|=>)\s+(?=['\"]?(?:[a-zA-Z]:[\\/]|/|\\\\))",
                    message, flags=re.I)[-1]
    match = PATH_START.search(part)
    if not match:
        return ""
    value = re.split(r":\s+|：\s*| - (?=can't|cannot|file |the process|access |being |"
                     r"sharing violation|must |needs? |(?:is )?opened|另一个|进程无法|文件被占用|拒绝访问)",
                     match[1], maxsplit=1, flags=re.I)[0]
    return value.strip(" \t\"'")


def batches(items, limit=12000):
    """Bound both the argument count and the Windows command-line length."""
    batch, length = [], 0
    for item in items:
        size = len(exact(item).encode("utf-16-le")) // 2 + 20
        if batch and (length + size > limit or len(batch) >= 128):
            yield batch
            batch, length = [], 0
        batch.append(item)
        length += size
    if batch:
        yield batch


class Sync:
    def __init__(self, context):
        self.context = context
        self.suffix = f"@{context['cl']}" if context["cl"] else ""
        self.actions = Counter()
        self.groups = {name: {} for name in GROUPS}
        self.blocked = set()
        self.started = False

    def call(self, command, *args, **kwargs):
        return p4(self.context["directory"], command, *args,
                  workspace=self.context["workspace"], **kwargs)

    def local_paths(self, paths):
        """Map depot-only tagged output in batches, not one P4 process per file."""
        remote = [p for p in paths if p.startswith("//")]
        mapping = {}
        if remote:
            for row in self.call("where", *(exact(p) for p in remote)):
                if "unmap" not in row and row.get("path"):
                    for field in ("depotFile", "clientFile"):
                        if row.get(field):
                            mapping[row[field]] = row["path"]
                    if len(remote) == 1:
                        mapping[remote[0]] = row["path"]
        return [mapping.get(path, path) for path in paths]

    def pending(self):
        files = {}

        def read_text(row, text):
            # Some servers send the resolve preview as informational text.
            if " - " in text and not row.get("severity") and "no file" not in text.lower():
                path = text.rsplit(" - ", 1)[0].strip()
                if Path(path).is_absolute() or path.startswith("//"):
                    path = self.local_paths([path])[0]
                    files[key(path)] = path
                    return True
            return False

        for row in self.call("resolve", "-n", on_message=read_text):
            path = row.get("clientFile") or row.get("path") or row.get("depotFile")
            if not path:
                raise RuntimeError(f"无法识别待 Resolve 的目标文件 {row}")
            path = self.local_paths([path])[0]
            files[key(path)] = path
        return files

    def note(self, group, path, detail=""):
        index = key(path) if path else detail
        record = self.groups[group].setdefault(index, {"path": path, "messages": []})
        if detail and detail not in record["messages"]:
            record["messages"].append(detail)
        if path:
            self.blocked.add(index)

    def classify(self, row, text, single=None):
        """Leave connection, authentication and other global errors to p4()."""
        handled, unknown = False, False
        # A diagnostic may wrap the OS error onto the line following the path.
        for message in re.sub(r":\r?\n[ \t]*", ": ", text).splitlines():
            if WRITABLE.search(message):
                group = "writable"
            elif BUSY.search(message):
                group = "busy"
            elif DENIED.search(message) or CONFLICT.search(message):
                group = "other"
            else:
                # Never swallow a global error in the same record.
                if int(row.get("severity", 0)) >= 3 and message.strip():
                    unknown = True
                continue
            path = row.get("clientFile") or row.get("path") or message_path(message)
            path = path or row.get("depotFile") or single
            if not path and group == "other":
                unknown = True
                continue
            if path and path.startswith("//"):
                path = re.sub(r"#(?:\d+|head|none)$", "", path)
                self.blocked.add(key(path))
                path = self.local_paths([path])[0]
            self.note(group if path else "other", path or "", message)
            handled = True
        return handled and not unknown

    def transfer(self, paths=None, force=False):
        """Only the initial call may have a workspace-wide file specification."""
        if paths is None:
            if force:
                raise ValueError("禁止强制同步整个工作区。")
            args = [self.suffix] if self.suffix else []
        else:
            if not paths:
                return False
            args = (["-f"] if force else []) + [exact(path) + self.suffix for path in paths]
        failed = False

        def read_message(row, message):
            nonlocal failed
            single = paths[0] if paths and len(paths) == 1 else None
            if self.classify(row, message, single):
                failed = True
                return True
            return False

        self.started = True
        for row in self.call("sync", *args, on_message=read_message):
            if row.get("action"):
                self.actions[row["action"]] += 1
        return failed

    def supplement(self, batch):
        # A failed P4 command can leave the tail of the batch unprocessed.
        # Exclude the new failures, then subdivide; recursion always shrinks.
        todo = [path for path in batch if key(path) not in self.blocked]
        if not todo or not self.transfer(todo) or len(todo) == 1:
            return
        mid = len(todo) // 2
        self.supplement(todo[:mid])
        self.supplement(todo[mid:])

    def resume(self, before):
        args = [self.suffix] if self.suffix else []
        print("检测到文件异常，检查剩余文件并跳过已记录的异常。", flush=True)
        # Finish the preview before making further changes. Spill large previews
        # to disk and use the same target CL on every batch.
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as pending:
            for row in self.call("sync", "-n", *args, on_message=self.classify):
                if row.get("action") in ("opened", "resolve", "skipped"):
                    continue
                path = row.get("clientFile") or row.get("path") or row.get("depotFile")
                if not path:
                    raise RuntimeError(f"无法识别待同步文件 {row}")
                if key(path) in self.blocked or key(row.get("depotFile") or path) in self.blocked:
                    continue
                try:
                    exact(path)
                except ValueError as exc:
                    self.note("other", path, str(exc))
                else:
                    pending.write(json.dumps(path) + "\n")
            pending.seek(0)
            for batch in batches(json.loads(line) for line in pending):
                remaining = []
                for path in self.local_paths(batch):
                    if key(path) in before or key(path) in self.blocked:
                        continue
                    if path.startswith("//"):
                        self.note("other", path, "找不到对应的本地映射，未补充同步。")
                    else:
                        remaining.append(path)
                for local_batch in batches(remaining):
                    self.supplement(local_batch)

    def resolve_groups(self, before, after):
        for index, path in after.items():
            group = "history" if index in before else "new"
            self.note(group, path)
            previous = self.groups["other"].get(index)
            if previous and all(CONFLICT.search(s) for s in previous["messages"]):
                self.groups[group][index]["messages"] = previous["messages"]
                del self.groups["other"][index]

    def run(self):
        before = self.pending()
        try:
            if self.transfer():
                self.resume(before)
            self.resolve_groups(before, self.pending())
        except (RuntimeError, ValueError, OSError):
            self.report(incomplete=True)
            raise
        return self.report()

    def report(self, incomplete=False, selected_only=False):
        for group in ("busy", "other"):
            for index, entry in list(self.groups[group].items()):
                if not entry["path"]:
                    continue
                try:
                    holders = file_holders.find(entry["path"])
                except OSError as exc:
                    entry["messages"].append(f"未能读取占用进程 {exc}")
                    holders = []
                if holders:
                    entry["holders"] = holders
                    if group == "other":
                        self.groups["busy"][index] = self.groups[group].pop(index)

        summary = "，".join(f"{key} {count}" for key, count in self.actions.items())
        if summary:
            print(f"P4 返回的文件操作统计（{summary}）")
        entries = []
        for group, title in GROUPS.items():
            items = self.groups[group]
            if not items:
                continue
            print(f"\n{title} [{group}] 共 {len(items)} 个")
            for index in sorted(items):
                item = items[index]
                item.update(group=group, id=len(entries) + 1)
                entries.append(item)
                print(f"  [{item['id']}] {item['path'] or '路径未知'}")
                for message in item["messages"]:
                    print(f"      {message}")
                for holder in item.get("holders", []):
                    print(f"      {holder['name']} (PID {holder['pid']})")
                if group == "busy" and not item.get("holders"):
                    print("      未定位到占用进程")
        if incomplete:
            print("本次检查未完成，异常清单可能不完整。", file=sys.stderr)
        if not entries:
            if not incomplete:
                print("所选文件处理完成，其他文件仍按原清单处理。" if selected_only
                      else "同步命令完成，未发现待处理文件。")
            return 1 if incomplete else 0
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="p4-get-revision-", suffix=".json", delete=False,
        ) as report:
            json.dump({"context": self.context, "entries": entries, "incomplete": incomplete},
                      report, ensure_ascii=False, indent=2)
        print(f"\n完整异常清单 {report.name}")
        print("请按类别选择操作和文件编号。未选择的文件保持现状。")
        return 1 if incomplete else 4
