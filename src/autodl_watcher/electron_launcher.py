"""用已选项目解释器启动Electron，桌面后台继承同一个Conda环境。"""
from __future__ import annotations

import os
import subprocess
import sys

from .paths import source_root


if os.name == "nt":
    from .windows_activation import launch_or_activate as _run_desktop
else:
    def _run_desktop(command, **options):
        return subprocess.run(command, check=False, **options).returncode


def _windows_file_version(executable):
    """从旧版品牌 EXE 的 VS_FIXEDFILEINFO 读取主、次、修订版本。"""
    import ctypes
    from ctypes import wintypes

    version = ctypes.WinDLL("version", use_last_error=True)
    size = version.GetFileVersionInfoSizeW(str(executable), None)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    data = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(executable), 0, size, data):
        raise ctypes.WinError(ctypes.get_last_error())
    words = ctypes.POINTER(wintypes.DWORD)()
    length = wintypes.UINT()
    if not version.VerQueryValueW(data, "\\", ctypes.byref(words), ctypes.byref(length)):
        raise ctypes.WinError(ctypes.get_last_error())
    if length.value < 16 or words[0] != 0xFEEF04BD:
        raise ValueError("无法识别文件版本信息")
    return f"{words[2] >> 16}.{words[2] & 0xffff}.{words[3] >> 16}"


def _check_windows_runtime(executable):
    dist = executable.parent
    hint = "请关闭该项目窗口，在仓库根运行 npm.cmd run setup-runtime --prefix desktop。"
    try:
        expected = (dist / "version").read_text(encoding="utf-8").strip()
        try:
            actual = (dist / "autodl-electron-version").read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            actual = _windows_file_version(executable)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"无法核对 Electron 运行时版本：{exc}。{hint}") from exc
    if not expected or expected != actual:
        raise RuntimeError(f"Electron 主程序版本 {actual or '未知'} 与运行时 {expected or '未知'} 不一致。{hint}")


def launch(arguments=()):
    from .launcher import child_environment, project_python

    checkout = source_root()
    if checkout is None:
        raise RuntimeError("Electron界面需要项目源码。请克隆仓库，在项目Conda环境安装并按README启动。")
    desktop = checkout / "desktop"
    runtime_name = {
        "win32": "autodl-watcher-desktop.exe",
        "darwin": "Electron.app/Contents/MacOS/Electron",
    }.get(sys.platform, "electron")
    executable = desktop / "node_modules/electron/dist" / runtime_name
    if not executable.is_file():
        raise RuntimeError("缺少本项目Electron运行时。请在仓库根的PowerShell执行 npm.cmd run setup-runtime --prefix desktop。"
                           "如果还未安装界面依赖，请先执行 npm.cmd ci --prefix desktop。")
    if sys.platform == "win32":
        _check_windows_runtime(executable)
    environment = child_environment()
    environment.update(AUTODL_PYTHON=project_python(), PYTHONIOENCODING="utf-8")
    environment.pop("ELECTRON_RUN_AS_NODE", None)
    # Electron拥有窗口，Python后台与已有采集worker共用明确的项目解释器。
    command = [str(executable), str(desktop), *arguments]
    code = _run_desktop(command, cwd=checkout, env=environment, stdout=sys.stdout, stderr=sys.stderr)
    if code:
        raise RuntimeError(f"Electron界面退出，状态码{code}，请查看.ui/startup.log。")
    return code
