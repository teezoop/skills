"""Run the P4 phase of kg_update_c7project from the UE Git worktree root."""

import argparse
import os
import re
import stat
import subprocess
import sys
from pathlib import Path


TAG = re.compile(r"\[(kgcode-release-c7-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{4})\]")


def linked_client():
    root = Path.cwd().resolve()
    top = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], capture_output=True, encoding="utf-8",
    )
    if top.returncode or not top.stdout.strip() or Path(top.stdout.strip()).resolve() != root:
        raise RuntimeError(f"请在 UE Git 仓库根目录调用，当前目录为 {root}。")
    if not (root / "Engine").is_dir():
        raise RuntimeError(f"{root} 缺少 Engine 目录。")
    client = root / "Client"
    if not client.is_dir():
        raise RuntimeError(f"{client} 缺失、链接失效或不是目录。")
    # Windows junctions have a mount-point reparse tag and are not symlinks.
    junction = os.name == "nt" and client.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    target = client.resolve(strict=True)
    if not (client.is_symlink() or junction) or target == root or root in target.parents:
        raise RuntimeError(f"{client} 必须是指向 Git 仓库外 P4 目录的符号链接或 Junction。")
    return target


def engine_path(revision, client, workspace):
    from p4_sync import exact

    # The workspace may be a virtual stream that excludes Engine entirely.
    spec = os.path.join(exact(str(client)), "...")
    rows = list(revision.p4(client, "where", spec, workspace=workspace))
    paths = set()
    for row in rows:
        if "unmap" in row:
            continue
        depot = row.get("depotFile", "")
        if not depot.startswith("//") or not depot.endswith("/Client/...") or "\ufffd" in depot:
            raise RuntimeError(f"无法从 Client 的 P4 映射定位 Engine，映射为 {depot!r}。")
        paths.add(depot[:-len("/Client/...")] + "/Engine/...")
    if len(paths) != 1:
        raise RuntimeError(f"无法唯一确定 {client} 的 P4 映射，请核对 {workspace} 的视图。")
    return paths.pop()


def make_sync(revision, context):
    class StrictSync(revision.Sync):
        # p4-get-revision normally resumes after file errors. Never run
        # supplementary syncs or attempt a resolve in this workflow.
        def pending(self):
            files = super().pending()
            if files and not self.started:
                self.resolve_groups(files, files)
                self.report()
                raise RuntimeError("工作区已有待 Resolve 文件。")
            return files

        def classify(self, row, text, single=None):
            severity = int(row.get("severity", 0))
            if super().classify(row, text, single) or severity >= 3:
                raise RuntimeError(f"P4 同步出错，已停止。{text}")
            # P4 uses a warning (generic EV_EMPTY) for an up-to-date workspace.
            if severity == 2 and str(row.get("generic")) != "17":
                raise RuntimeError(f"P4 警告，无法确认同步完整。{text}")
            return False

        def call(self, command, *args, **kwargs):
            for row in super().call(command, *args, **kwargs):
                if command == "sync" and row.get("action") in ("opened", "resolve", "skipped"):
                    raise RuntimeError(f"P4 返回未完成的文件操作 {row}")
                yield row

    return StrictSync(context)


def engine_tag(revision, client, workspace, engine, target):
    # Small pages avoid scanning a long, sparse history of engine releases.
    upper = int(target)
    while upper > 0:
        rows = list(revision.p4(
            client, "changes", "-s", "submitted", "-l", "-m", "2",
            f"{engine}@1,{upper}", workspace=workspace,
        ))
        if not rows:
            break
        for row in rows:
            change = int(row["change"])
            if not 0 < change <= upper or not row.get("desc"):
                raise RuntimeError(f"无法核实 Engine 提交 CL {change} 的顺序或描述。")
            desc = row["desc"]
            tags = set(TAG.findall(desc))
            if len(tags) > 1 or "[kgcode-release-c7-" in TAG.sub("", desc):
                raise RuntimeError(f"Engine CL {change} 的引擎标签不唯一或格式异常。")
            if tags:
                return change, tags.pop()
            upper = change - 1
    raise RuntimeError(f"{engine} 在 CL {target} 及以前找不到引擎标签。")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("targetRevision", help="必填，已提交的 P4 正整数 CL")
    parser.add_argument("--p4-skill", required=True, type=Path, help="p4-get-revision 技能目录")
    args = parser.parse_args()
    target = args.targetRevision
    if not re.fullmatch("[1-9][0-9]*", target):
        parser.error("targetRevision 必须是一个正整数 P4 CL，不能省略或使用最新版本。")

    sync = None
    synced = False
    try:
        client = linked_client()
        scripts = args.p4_skill.resolve() / "scripts"
        if not (scripts / "p4_get_revision.py").is_file():
            raise RuntimeError(f"找不到 p4-get-revision 脚本目录 {scripts}。")
        sys.path.insert(0, str(scripts))
        import p4_get_revision as revision

        name, root, details = revision.select_workspace(client, None)
        engine = engine_path(revision, client, name)
        revision.check_change(client, name, target)
        print(f"Client={client}\nWorkspace={name}\nRoot={root}\ntargetRevision={target}", flush=True)
        sync = make_sync(revision, {
            "directory": str(client), "workspace": name, "root": root, "cl": target,
            "user": details.get("userName"), "server": details.get("serverAddress"),
        })
        if sync.run() != 0:
            raise RuntimeError("P4 同步有待处理项，已停止。")
        synced = True
        print(f"p4Changed={str(bool(sync.actions)).lower()}\nEngine={engine}", flush=True)
        change, tag = engine_tag(revision, client, name, engine, target)
        print(f"engineCL={change}\ntargetGittag={tag}")
    except (KeyboardInterrupt, ImportError, KeyError, OSError, RuntimeError, ValueError) as exc:
        if synced:
            phase = "P4 同步已完成，引擎标签查询失败"
        elif sync and sync.started:
            phase = "P4 同步未完成，工作区可能已部分更新"
        else:
            phase = "预检失败，未执行同步"
        interrupted = isinstance(exc, KeyboardInterrupt)
        print(f"{phase}。{'用户中断。' if interrupted else exc}", file=sys.stderr)
        return 130 if interrupted else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
