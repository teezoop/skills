"""Apply one user-selected action to explicit entries from a sync report."""

import argparse
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

import file_holders
from p4_get_revision import check_change, info, workspace_root
from p4_sync import Sync, exact, key


RESOLVE = {"merge": "-am", "yours": "-ay", "theirs": "-at"}
ACTIONS = {
    "new": RESOLVE,
    "history": RESOLVE,
    "busy": ("retry", "close", "kill"),
    "writable": ("retry", "backup", "force"),
}


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("report", type=Path)
    parser.add_argument("group", choices=ACTIONS)
    parser.add_argument("action")
    selected = parser.add_mutually_exclusive_group(required=True)
    selected.add_argument("--all", action="store_true", help="仅选择当前类别的全部文件")
    selected.add_argument("--ids", type=int, nargs="+", help="用户选择的清单编号")
    parser.add_argument("--pids", type=int, nargs="+", help="用户明确授权关闭的占用进程")
    args = parser.parse_args(argv)
    if args.action not in ACTIONS[args.group]:
        parser.error(f"{args.group} 支持的操作为 {', '.join(ACTIONS[args.group])}")
    if bool(args.pids) != (args.action in ("close", "kill")):
        parser.error("仅 close 和 kill 操作需要且必须提供 --pids。")
    return args


def select(report, args):
    candidates = {entry["id"]: entry for entry in report["entries"] if entry["group"] == args.group}
    ids = sorted(candidates) if args.all else sorted(set(args.ids))
    if not ids or not set(ids).issubset(candidates):
        raise ValueError("所选编号为空、不存在或跨越了不同类别。")
    root = Path(report["context"]["root"])
    if not root.is_absolute():
        raise ValueError("无法验证工作区根目录。")
    for index in ids:
        path = Path(candidates[index]["path"])
        exact(str(path))
        if path.is_dir() or path.is_symlink() or root.resolve() not in path.resolve().parents:
            raise ValueError(f"文件不在工作区内，或路径无法安全确认 {path}")
    return [candidates[index] for index in ids]


def validate_context(ctx):
    directory, name = ctx["directory"], ctx["workspace"]
    if not name or not Path(directory).is_dir():
        raise ValueError("原工作目录或工作区不可用。")
    details = info(directory, name)
    if (key(workspace_root(details, name)) != key(ctx["root"])
            or details.get("serverAddress") != ctx["server"]
            or details.get("userName") != ctx["user"]):
        raise ValueError("工作区、服务器或用户已变化，取消处理。")
    if ctx["cl"] is not None:
        if not re.fullmatch("[1-9][0-9]*", ctx["cl"]):
            raise ValueError("清单中的 CL 无效。")
        check_change(directory, name, ctx["cl"])


def close_holders(entries, pids, force):
    """Require overlap between the reported holder and a live, per-file query."""
    verified = {}
    for entry in entries:
        authorized = {(item["pid"], item["started"]) for item in entry.get("holders", [])
                      if item["pid"] in pids}
        if authorized:
            for item in file_holders.find(entry["path"]):
                if (item["pid"], item["started"]) in authorized:
                    verified[item["pid"]] = item
    if set(pids) != set(verified):
        raise ValueError("指定 PID 未占用所选文件或进程身份已变化，未关闭程序。可选择普通重试。")
    for pid, holder in verified.items():
        file_holders.stop(holder, force)
        print(f"进程已退出 {holder['name']} (PID {pid})")


def backup_directory(workspace):
    if workspace in (".", "..") or re.search(r'[\\/:*?"<>|]', workspace):
        raise ValueError("工作区名称无法用作备份目录。")
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder = Path.home() / ".p4-get-revision" / "backups" / workspace / timestamp
    folder.mkdir(parents=True, exist_ok=False)
    print(f"备份目录 {folder}", flush=True)
    return folder


def backup(path, root, folder):
    source = Path(path)
    target = folder / source.resolve().relative_to(root.resolve())
    target.parent.mkdir(parents=True, exist_ok=True)
    before = source.stat()
    with source.open("rb") as reader, target.open("xb") as writer:
        shutil.copyfileobj(reader, writer)
        writer.flush()
        os.fsync(writer.fileno())
    after = source.stat()
    if (target.stat().st_size != before.st_size or after.st_size != before.st_size
            or before.st_mtime_ns != after.st_mtime_ns):
        raise OSError("备份不完整或源文件已变化。")
    print(f"已备份 {target}", flush=True)


def apply(sync, entries, args):
    paths = [entry["path"] for entry in entries]
    before = sync.pending()
    if args.pids:
        close_holders(entries, args.pids, force=args.action == "kill")
    folder = backup_directory(sync.context["workspace"]) if args.action == "backup" else None
    for path in paths:
        if args.action in RESOLVE:
            if key(path) not in before:
                print(f"已不在待 Resolve 清单中，跳过 {path}")
                continue
            for row in sync.call("resolve", RESOLVE[args.action], exact(path)):
                print(f"{path} {row.get('how') or row.get('action') or ''}")
            continue
        if folder:
            try:
                backup(path, Path(sync.context["root"]), folder)
            except (OSError, ValueError) as exc:
                sync.note("writable", path, f"备份失败，未覆盖 {exc}")
                continue
        sync.transfer([path], force=args.action in ("force", "backup"))

    # Only report the selected files here. Previous IDs remain valid for
    # other groups in the original immutable report.
    after = sync.pending()
    for path in paths:
        index = key(path)
        if index in after:
            group = args.group if args.action in RESOLVE else ("history" if index in before else "new")
            sync.note(group, path)
    return sync.report(selected_only=True)


def main(argv=None):
    args = parse_args(argv)
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
        entries = select(report, args)
        validate_context(report["context"])
        return apply(Sync(report["context"]), entries, args)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        print(f"后续操作未完成。{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
