"""Sync one entire Perforce workspace to head or to a submitted changelist."""

import argparse
import re
import sys
from pathlib import Path

from p4_sync import Sync, p4


class NeedWorkspace(RuntimeError):
    """The caller needs to ask the user which workspace to use."""


def info(directory, name=None):
    rows = list(p4(directory, "info", workspace=name))
    if len(rows) != 1:
        raise RuntimeError("无法读取 p4 info，请检查当前 P4 连接。")
    return rows[0]


def workspace_root(details, name):
    # 'p4 client -o' can return a new client template for an unknown name.
    # 'info' reports an existing client's effective root, including AltRoots.
    root = details.get("clientRoot")
    if (details.get("clientName") != name or not root
            or root == "*unknown*" or "\ufffd" in name + root):
        raise NeedWorkspace(f"无法确认工作区 {name} 及其根目录，请指定有效的 Workspace。")
    return root


def select_workspace(directory, requested):
    if requested:
        details = info(directory, requested)
        return requested, workspace_root(details, requested), details

    current = info(directory)
    user = current.get("userName")
    if not user or user == "*unknown*":
        raise NeedWorkspace("无法识别当前 P4 用户，请检查连接或指定 Workspace。")
    host = current.get("clientHost", "").casefold()
    active = current.get("clientName")
    matches = {}
    clients = {}
    for client in p4(directory, "clients", "-u", user):
        if not client.get("client"):
            raise RuntimeError("无法解析 p4 clients 返回的工作区名称。")
        clients[client["client"]] = client.get("Host", "")
    # P4CONFIG may select a shared client that is absent from 'clients -u'.
    if active and active != "*unknown*" and current.get("clientRoot"):
        clients.setdefault(active, host)

    for name, client_host in clients.items():
        if client_host and client_host.casefold() != host:
            continue
        details = current if name == active else info(directory, name)
        root = workspace_root(details, name)
        if not Path(root).is_absolute():
            continue
        path = Path(root).resolve()
        if directory == path or path in directory.parents:
            matches[name] = (root, details)

    if not matches:
        raise NeedWorkspace(f"未找到与 {directory} 匹配的工作区，请提供 Workspace 名称或本地目录。")
    if len(matches) > 1:
        options = "\n".join(f"  {name}  {root}" for name, (root, _) in sorted(matches.items()))
        raise NeedWorkspace(f"{directory} 匹配多个工作区，请选择 Workspace\n{options}")
    name, (root, details) = next(iter(matches.items()))
    return name, root, details


def check_change(directory, workspace, cl):
    # Read at most one submitted change without fetching its file list.
    rows = list(p4(
        directory, "changes", "-s", "submitted", "-e", cl,
        "-r", "-m", "1", workspace=workspace,
    ))
    if not rows or str(rows[0].get("change")) != cl:
        raise RuntimeError(f"无法确认 CL {cl} 已提交且可见，请检查编号和访问权限。")


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="同步整个 P4 工作区。省略 CL 时获取最新版本。", allow_abbrev=False,
    )
    parser.add_argument("cl", nargs="?", metavar="CL", help="已提交的 Changelist 编号")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--workspace", help="指定 Workspace 名称")
    target.add_argument("--path", help="按本地目录匹配工作区，默认使用当前目录")
    args = parser.parse_args(argv)
    if args.cl is not None and not re.fullmatch(r"[1-9][0-9]*", args.cl):
        parser.error("CL 必须是正整数。")
    if args.workspace is not None and not args.workspace.strip():
        parser.error("Workspace 名称不能为空。")
    if args.path is not None and not args.path.strip():
        parser.error("本地目录不能为空。")
    return args


def main(argv=None):
    args = parse_args(argv)
    sync = None
    try:
        directory = Path(args.path or ".").expanduser().resolve()
        if not directory.is_dir():
            raise NeedWorkspace(f"本地目录不存在或不可访问，请核对路径或指定 Workspace\n{directory}")
        name, root, details = select_workspace(directory, args.workspace)
        if args.cl:
            check_change(directory, name, args.cl)
        target = f"CL {args.cl}" if args.cl else "最新版本"
        print(f"同步整个工作区 {name}（{root}）至{target}", flush=True)
        sync = Sync({
            "directory": str(directory), "workspace": name, "root": root, "cl": args.cl,
            "user": details.get("userName"), "server": details.get("serverAddress"),
        })
        return sync.run()
    except NeedWorkspace as exc:
        print(f"未执行同步。{exc}", file=sys.stderr)
        return 3
    except (RuntimeError, OSError, ValueError) as exc:
        status = "同步未完成，可能已有部分文件更新。" if sync and sync.started else "未执行同步。"
        print(f"{status}{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
