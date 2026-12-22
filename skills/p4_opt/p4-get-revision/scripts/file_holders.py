"""Windows Restart Manager queries and opt-in handling of one verified PID."""

import ctypes as ct
import os
from ctypes import wintypes as w


class UniqueProcess(ct.Structure):
    _fields_ = [("pid", w.DWORD), ("started", w.FILETIME)]


class ProcessInfo(ct.Structure):
    _fields_ = [
        ("process", UniqueProcess), ("name", w.WCHAR * 256),
        ("service", w.WCHAR * 64), ("kind", ct.c_int), ("status", w.ULONG),
        ("session", w.DWORD), ("restartable", w.BOOL),
    ]


def ticks(value):
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def find(path):
    """Query a single file to keep each process associated with the right file."""
    if os.name != "nt" or not os.path.isabs(path) or path.startswith("//"):
        return []
    rm = ct.WinDLL("Rstrtmgr")
    session = w.DWORD()
    code = rm.RmStartSession(ct.byref(session), 0, ct.create_unicode_buffer(33))
    if code:
        raise ct.WinError(code)
    try:
        code = rm.RmRegisterResources(session, 1, (w.LPCWSTR * 1)(path), 0, None, 0, None)
        if code:
            raise ct.WinError(code)
        needed, count, reasons = w.UINT(), w.UINT(), w.DWORD()
        items = None
        for _ in range(4):
            code = rm.RmGetList(session, ct.byref(needed), ct.byref(count), items, ct.byref(reasons))
            if code != 234:  # ERROR_MORE_DATA, including changes between calls
                break
            count.value = needed.value
            items = (ProcessInfo * count.value)()
        if code:
            raise ct.WinError(code)
        return [
            {"pid": item.process.pid, "started": ticks(item.process.started),
             "name": item.name or "未知进程", "kind": item.kind}
            for item in (items or [])[:count.value]
        ]
    finally:
        rm.RmEndSession(session)


def close_window(pid):
    user = ct.WinDLL("user32", use_last_error=True)
    sent = False

    @ct.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(hwnd, param):
        nonlocal sent
        owner = w.DWORD()
        window = w.HWND(hwnd)
        user.GetWindowThreadProcessId(window, ct.byref(owner))
        if owner.value == pid and user.IsWindowVisible(window):
            sent = bool(user.PostMessageW(window, 0x0010, 0, 0))  # WM_CLOSE
        return not sent

    user.EnumWindows(visit, 0)
    if not sent:
        raise OSError(f"无法向 PID {pid} 的窗口发送关闭请求，请自行退出程序。")


def stop(holder, force):
    """Recheck creation time on the actual handle; never target an image name."""
    pid = holder["pid"]
    if os.name != "nt" or pid in (0, 4, os.getpid()) or holder["kind"] in (3, 1000):
        raise OSError(f"不能关闭此进程 PID {pid}。")
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = w.HANDLE
    # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, optionally PROCESS_TERMINATE.
    handle = w.HANDLE(kernel.OpenProcess(0x101000 | int(force), False, pid))
    if not handle:
        raise ct.WinError(ct.get_last_error())
    try:
        times = [w.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ct.byref(item) for item in times)):
            raise ct.WinError(ct.get_last_error())
        if ticks(times[0]) != holder["started"]:
            raise OSError(f"PID {pid} 已被复用，取消处理。")
        if force:
            if not kernel.TerminateProcess(handle, 1):
                raise ct.WinError(ct.get_last_error())
        else:
            close_window(pid)
        if kernel.WaitForSingleObject(handle, 5000) != 0:
            raise OSError(f"PID {pid} 尚未退出，请检查保存提示后重试。")
    finally:
        kernel.CloseHandle(handle)
