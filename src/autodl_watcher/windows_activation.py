"""Windows 源码入口按资料目录合并重复启动，只唤回该实例的主窗口。"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
from functools import lru_cache
import hashlib
import mmap
import os
from pathlib import Path
import struct
import subprocess
import time


class _FlashInfo(ctypes.Structure):
    _fields_ = [("cbSize", w.UINT), ("hwnd", w.HWND), ("dwFlags", w.DWORD),
                ("uCount", w.UINT), ("dwTimeout", w.DWORD)]


@lru_cache(maxsize=1)
def _api():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    for fn, result, args in (
        (kernel.CreateMutexW, w.HANDLE, (ctypes.c_void_p, w.BOOL, w.LPCWSTR)),
        (kernel.WaitForSingleObject, w.DWORD, (w.HANDLE, w.DWORD)),
        (kernel.ReleaseMutex, w.BOOL, (w.HANDLE,)),
        (kernel.OpenProcess, w.HANDLE, (w.DWORD, w.BOOL, w.DWORD)),
        (kernel.QueryFullProcessImageNameW, w.BOOL, (w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD))),
        (kernel.CloseHandle, w.BOOL, (w.HANDLE,)),
        (user.FindWindowExW, w.HWND, (w.HWND, w.HWND, w.LPCWSTR, w.LPCWSTR)),
        (user.EnumWindows, w.BOOL, (callback, w.LPARAM)),
        (user.GetWindowThreadProcessId, w.DWORD, (w.HWND, ctypes.POINTER(w.DWORD))),
        (user.GetClassNameW, ctypes.c_int, (w.HWND, w.LPWSTR, ctypes.c_int)),
        (user.GetWindowTextW, ctypes.c_int, (w.HWND, w.LPWSTR, ctypes.c_int)),
        (user.IsWindowVisible, w.BOOL, (w.HWND,)),
        (user.IsIconic, w.BOOL, (w.HWND,)),
        (user.ShowWindowAsync, w.BOOL, (w.HWND, ctypes.c_int)),
        (user.SetForegroundWindow, w.BOOL, (w.HWND,)),
        (user.GetForegroundWindow, w.HWND, ()),
        (user.GetLastActivePopup, w.HWND, (w.HWND,)),
        (user.FlashWindowEx, w.BOOL, (ctypes.POINTER(_FlashInfo),)),
    ):
        fn.restype, fn.argtypes = result, args
    return kernel, user, callback


def _instance_name(profile):
    key = os.path.normcase(os.path.realpath(profile)).encode("utf-8")
    return "Local\\AutoDLWatcher-" + hashlib.sha256(key).hexdigest()


def _image(pid):
    kernel, _, _ = _api()
    process = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        size = w.DWORD(32768)
        name = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(process, 0, name, ctypes.byref(size)):
            return None
        return Path(name.value).resolve()
    finally:
        kernel.CloseHandle(process)


def _chromium_owner(profile):
    # 兼容从 Electron 直接启动或更新前已打开的实例。消息窗口标题是该实例的 userData 全路径。
    _, user, _ = _api()
    # Electron 的 path.resolve 保留目录联接名，Python 的 resolve 会解析到物理目录。
    for candidate in dict.fromkeys((profile, profile.resolve())):
        handle = user.FindWindowExW(w.HWND(-3), None, "Chrome_MessageWindow", str(candidate))
        if handle:
            pid = w.DWORD()
            user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
            if pid.value:
                return pid.value
    return 0


def _verified_owner(profile, executable):
    pid = _chromium_owner(profile)
    if pid:
        image = _image(pid)
        if image is None and _chromium_owner(profile) != pid:
            return 0  # 查进程期间旧实例已退出。
        if image == executable or (image and image.name.lower() == "autodl-desktop.exe"
                and (image.parent / "resources/app.asar").is_file()
                and (image.parent / "resources/backend/autodl-backend.exe").is_file()):
            return pid
        raise RuntimeError("当前资料目录已被另一个程序占用，无法确认其主窗口身份。")
    return 0


def _show_main_window(pid):
    _, user, callback = _api()
    found = []

    @callback
    def visit(handle, _):
        owner = w.DWORD()
        user.GetWindowThreadProcessId(handle, ctypes.byref(owner))
        if owner.value == pid:
            title, cls = ctypes.create_unicode_buffer(64), ctypes.create_unicode_buffer(64)
            user.GetClassNameW(handle, cls, len(cls))
            user.GetWindowTextW(handle, title, len(title))
            if cls.value == "Chrome_WidgetWin_1" and title.value == "Auto算力与训练调度":
                found.append(handle)
                return False
        return True

    user.EnumWindows(visit, 0)
    if not found:
        return False
    handle = found[0]
    if user.IsIconic(handle):
        user.ShowWindowAsync(handle, 9)  # SW_RESTORE
    elif not user.IsWindowVisible(handle):
        user.ShowWindowAsync(handle, 5)  # SW_SHOW
    for _ in range(8):
        if user.IsWindowVisible(handle) and not user.IsIconic(handle):
            break
        time.sleep(.025)
    else:
        return False
    popup = user.GetLastActivePopup(handle)
    user.SetForegroundWindow(popup if popup and user.IsWindowVisible(popup) else handle)
    foreground_pid = w.DWORD()
    user.GetWindowThreadProcessId(user.GetForegroundWindow(), ctypes.byref(foreground_pid))
    current = w.DWORD()
    user.GetWindowThreadProcessId(handle, ctypes.byref(current))
    if current.value != pid or not user.IsWindowVisible(handle) or user.IsIconic(handle):
        return False  # 还原或切前台期间窗口可能已经关闭。
    if foreground_pid.value == pid:
        return "已唤回主窗口"
    # Windows 保留用户的前台焦点时，在任务栏提示已恢复的窗口。
    flash = _FlashInfo(ctypes.sizeof(_FlashInfo), handle, 2, 3, 0)
    user.FlashWindowEx(ctypes.byref(flash))
    return "窗口已显示，已请求任务栏提醒"


def activate_running(checkout, data_root):
    executable = (Path(checkout) / "desktop/node_modules/electron/dist/autodl-watcher-desktop.exe").resolve()
    profile = Path(os.path.abspath(data_root)) / ".ui/electron"
    pid = _verified_owner(profile, executable)
    return pid and _show_main_window(pid)


def _wait_for_window(profile, executable, deadline):
    while pid := _verified_owner(profile, executable):
        status = _show_main_window(pid)
        if status:
            return f"PID {pid} · {status}"
        if time.monotonic() >= deadline:
            raise RuntimeError("已有 Electron 实例尚未显示主窗口；请查看 .ui/startup.log。")
        time.sleep(.15)
    return None


@contextmanager
def _mutex(name):
    kernel, _, _ = _api()
    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        kernel.CloseHandle(handle)


def launch_or_activate(command, *, cwd, env, stdout, stderr):
    executable = Path(command[0]).resolve()
    profile = Path(os.path.abspath(env["AUTODL_APP_ROOT"])) / ".ui/electron"
    name = _instance_name(profile)
    kernel, _, _ = _api()
    deadline = time.monotonic() + 120

    # 首个源码启动器持有互斥量并公布自己创建的 Electron PID。内核对象在进程退出后释放。
    with _mutex(name) as gate, mmap.mmap(-1, 4, tagname=name + "-pid") as owner:
        waiting = False
        while True:
            wait = kernel.WaitForSingleObject(gate, 0)
            if wait in (0, 0x80):  # 获得所有权，或接管异常退出的启动器。
                break
            if wait != 0x102:
                raise ctypes.WinError(ctypes.get_last_error())
            pid = struct.unpack("<I", owner[:])[0]
            if not waiting:
                print("[重复启动] 等待同一资料目录的主窗口", file=stdout, flush=True)
                waiting = True
            image = _image(pid) if pid else None
            if image is not None and image != executable:
                raise RuntimeError("同一资料目录正由另一份程序使用，请切回该实例。")
            activation = _show_main_window(pid) if image == executable else None
            if activation:
                print(f"[重复启动] PID {pid} · {activation}", file=stdout, flush=True)
                return 0
            if time.monotonic() >= deadline:
                raise RuntimeError("同一资料目录的程序仍在启动，尚未确认主窗口可见；请查看 .ui/startup.log。")
            time.sleep(.15)

        try:
            owner[:] = b"\0" * 4
            # 直接打开的 Electron 没有 Python 互斥量。等已核实的原实例建窗，避免再次争用缓存。
            activation = _wait_for_window(profile, executable, deadline)
            if activation:
                print(f"[重复启动] {activation}", file=stdout, flush=True)
                return 0
            with subprocess.Popen(command, cwd=cwd, env={**env, "AUTODL_SOURCE_OWNER": "1"}, stdout=stdout, stderr=stderr) as process:
                owner[:] = struct.pack("<I", process.pid)
                print(f"[启动] Electron PID {process.pid} · {time.strftime('%Y-%m-%d %H:%M:%S')}", file=stdout, flush=True)
                code = process.wait()  # 前台启动器持有日志和子进程句柄直至窗口退出。
                if code == 73:  # 仅源码端约定的锁交接码；必须能核实已有窗口。
                    activation = _wait_for_window(profile, executable, time.monotonic() + 120)
                    if activation:
                        print(f"[共享资料] {activation}", file=stdout, flush=True)
                        return 0
                    raise RuntimeError("Electron 未取得资料目录的单实例锁，也未找到可唤回的窗口。请查看 .ui/startup.log。")
                if code:
                    print(f"[退出] Electron PID {process.pid} · 状态码 {code}", file=stderr, flush=True)
                return code
        finally:
            owner[:] = b"\0" * 4
            kernel.ReleaseMutex(gate)
