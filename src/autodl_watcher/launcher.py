"""源码GUI、CLI和同一Conda环境后台任务共用的启动边界。"""
from __future__ import annotations

import ctypes
from importlib import import_module
import importlib.metadata
import json
import re
from pathlib import Path
import os
import site
import sys
import traceback

from . import __version__
from .paths import application_root, prepare_application, source_root


def installed_runtime() -> bool:
    return bool(getattr(sys, "frozen", False) and Path(sys.executable).stem.lower() == "autodl-backend")


def worker_command(task: str, *arguments: str) -> list[str]:
    """源码与安装版共用任务名称，解释器和冻结程序参数分别匹配实际入口。"""
    modules = {"monitor": "autodl_watcher.main", "discover": "autodl_watcher.discovery",
               "login": "autodl_watcher.login", "exe-icon": "autodl_watcher.exe_icon"}
    module = modules[task]
    if installed_runtime():
        return [project_python(), task, *arguments]
    return [project_python(), "-s", "-u", "-m", module, *arguments]


def check_installed_environment() -> dict:
    """验证随包入口和业务资源来源，安装版不借用开发环境。"""
    supplied = os.environ.get("AUTODL_PROGRAM_RESOURCES", "")
    resources = Path(supplied)
    if not installed_runtime() or not supplied or not resources.is_absolute():
        raise RuntimeError("安装版后台需要由主程序从程序资源目录启动")
    expected = resources / "backend" / "autodl-backend.exe"
    if expected.resolve() != Path(sys.executable).resolve():
        raise RuntimeError("安装版后台与程序资源目录不匹配")
    if not Path(os.environ.get("AUTODL_APP_ROOT", "")).is_absolute():
        raise RuntimeError("安装版后台需要个人资料目录的绝对路径")
    root = application_root().resolve()
    program = resources.parent.resolve()
    project_install = (program == root / "installed" and (root / "src/autodl_watcher/__init__.py").is_file()
                       and (root / "installer").is_dir())
    if root.is_relative_to(program) or (program.is_relative_to(root) and not project_install):
        raise RuntimeError("个人资料目录须与程序目录分开")
    bundle = Path(sys._MEIPASS).resolve()
    if not Path(__file__).resolve().is_relative_to(bundle):
        raise RuntimeError("业务模块未从随包运行时加载")
    dependencies = {}
    for name in ("yaml", "dotenv", "playwright", "requests", "PIL"):
        module = import_module(name)
        location = Path(module.__file__).resolve()
        if not location.is_relative_to(bundle):
            raise RuntimeError(f"安装版依赖{name}未从随包运行时加载")
        dependencies[name] = {"module_paths": [str(location)]}
    return {"environment": "installed", "prefix": str(bundle), "python": str(expected.resolve()),
            "source_root": str(bundle), "resources": str(resources.resolve()), "user_site_enabled": False,
            "dependencies": dependencies}


def project_python() -> str:
    """后台使用当前项目解释器或随包程序，以保留日志和输入管道。"""
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonw.exe":
        executable = executable.with_name("python.exe")  # 只换同目录程序，不从PATH寻找另一个环境。
    if not executable.is_file():
        raise FileNotFoundError(f"项目解释器不存在：{executable}；请按README修复专用Conda环境")
    return str(executable)


def clear_installed_overrides(env):
    """安装版进程及子进程均使用随包解释器、证书和 Node 驱动。"""
    for key in tuple(env):
        if re.fullmatch(r"CONDA_.*|_CE_CONDA|_CE_M|VIRTUAL_ENV|SSL_CERT_FILE|REQUESTS_CA_BUNDLE|CURL_CA_BUNDLE|"
                        r"NODE_OPTIONS|ELECTRON_RUN_AS_NODE|PLAYWRIGHT_BROWSERS_PATH|PYTHONSTARTUP|PYTHONINSPECT|"
                        r"PYTHONHOME|PYTHONPATH", key, re.I):
            del env[key]


def child_environment(root: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    if installed_runtime():
        clear_installed_overrides(env)
    env.pop("PYTHONHOME", None)  # 防止继承全局Python的标准库位置。
    env.pop("PYTHONPATH", None)
    checkout = source_root()
    if checkout is not None:
        env["PYTHONPATH"] = str(checkout / "src")  # 仅增加当前源码，不带入其它项目的路径。
    env["AUTODL_APP_ROOT"] = str(root if root is not None else application_root())
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env


_ENV_HINT = "请按README使用 conda run -n <项目环境> --no-capture-output python -s 启动，并在同环境执行 pip install --no-user -e ."


def _source_environment():
    prefix = Path(sys.prefix).resolve()
    active = os.environ.get("CONDA_PREFIX", "")
    name = os.environ.get("CONDA_DEFAULT_ENV", "")
    if (not active or Path(active).resolve() != prefix or not (prefix / "conda-meta").is_dir()
            or name.lower() in {"", "base", "root"} or sys.prefix != sys.base_prefix):
        raise RuntimeError("需要专用Conda环境，不支持base、全局Python或venv。" + _ENV_HINT)
    manager = os.environ.get("CONDA_EXE", "")
    if manager and Path(manager).resolve().parent.parent == prefix:
        raise RuntimeError("当前解释器属于Conda base。" + _ENV_HINT)
    expected = os.environ.get("AUTODL_CONDA_ENV")
    if expected and expected != name:
        raise RuntimeError(f"Conda实际环境与指定环境不一致：{name} / {expected}。" + _ENV_HINT)
    if sys.version_info < (3, 10):
        raise RuntimeError("项目需要Python 3.10及以上，建议3.11。" + _ENV_HINT)
    return prefix, name


def check_environment() -> dict:
    """检查conda run实际选择的环境和依赖来源，不安装或修改任何配置。"""
    if installed_runtime():
        return check_installed_environment()
    prefix, name = _source_environment()
    hint = _ENV_HINT
    try:
        requirements = importlib.metadata.requires("autodl-gpu-watcher") or []
    except importlib.metadata.PackageNotFoundError:
        raise RuntimeError("当前项目尚未安装。" + hint) from None
    dependencies = {}
    for requirement in requirements:
        if "extra ==" in requirement:
            continue  # 可选构建工具不属于应用运行所需依赖。
        match = re.match(r"[A-Za-z0-9_.-]+", requirement)
        if match is None:
            continue
        package = match.group()
        try:
            distribution = importlib.metadata.distribution(package)
        except importlib.metadata.PackageNotFoundError:
            raise RuntimeError(f"项目环境缺少依赖：{package}。" + hint) from None
        location = Path(distribution.locate_file("")).resolve()
        if not location.is_relative_to(prefix):
            raise RuntimeError(f"依赖{package}来自项目环境之外：{location}。" + hint)
        module_name = {"PyYAML": "yaml", "python-dotenv": "dotenv", "Pillow": "PIL"}.get(
            package, package.replace("-", "_"))  # 仅转换发行名；依赖清单仍读取 pyproject 的安装元数据。
        try:
            module = import_module(module_name)  # 检查实际导入，避免正确元数据掩盖其他目录中的同名模块。
        except (ImportError, OSError) as exc:
            raise RuntimeError(f"无法导入依赖{package}：{exc}。" + hint) from exc
        origin = getattr(module, "__file__", None)
        module_paths = [Path(origin).resolve()] if origin else [
            Path(item).resolve() for item in getattr(module, "__path__", ())]  # 命名空间包检查每个搜索目录。
        if not module_paths or any(not item.is_relative_to(prefix) for item in module_paths):
            raise RuntimeError(f"依赖{package}实际导入来自项目环境之外或无法定位：{module_paths}。" + hint)
        dependencies[package] = {"version": distribution.version, "location": str(location),
                                 "module_paths": [str(item) for item in module_paths]}
    return {"environment": name, "prefix": str(prefix), "python": project_python(),
            "source_root": str(source_root() or Path(__file__).resolve().parent),
            "user_site_enabled": site.ENABLE_USER_SITE, "dependencies": dependencies}


def _version() -> bool:
    if "--version" not in sys.argv[1:]:
        return False
    print(f"Auto算力与训练调度 {__version__}")
    return True


def _startup_stream(path):
    if os.name != "nt":
        return path.open("a", encoding="utf-8")
    import msvcrt
    from ctypes import wintypes
    # Chromium 也直接写继承的句柄。让 Windows 在每次写入时追加，另一启动请求的日志才不会被旧文件偏移覆盖。
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x4, 0x3, None, 4, 0x80, None)  # FILE_APPEND_DATA, share read/write, OPEN_ALWAYS
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    except OSError:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    return os.fdopen(fd, "w", encoding="utf-8", buffering=1)


def gui_main(*, root: Path | None = None) -> None:
    """使用项目环境启动 Electron 桌面。"""
    if "--check-environment" in sys.argv[1:]:
        try:
            print(json.dumps(check_environment(), ensure_ascii=False))
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(2) from None
        return
    if _version():
        return
    if "--legacy-tk" in sys.argv[1:]:
        raise SystemExit("旧 Tk 界面已退役。移除 --legacy-tk 即可启动 Electron。")
    root = Path(root) if root is not None else application_root()
    log_path = root / ".ui/startup.log"
    streams = sys.stdout, sys.stderr
    previous_root = os.environ.get("AUTODL_APP_ROOT")
    try:
        preflight = os.environ.pop("AUTODL_PREFLIGHT_PYTHON", "")
        if os.name == "nt" and not sys.argv[1:] and (checkout := source_root()) is not None:
            from .windows_activation import activate_running
            _source_environment()
            if activate_running(checkout, root):
                return  # 旧轻量 EXE 也能通过源码入口唤回已验证的窗口。
        if preflight and Path(preflight).resolve() == Path(sys.executable).resolve():
            _source_environment()  # 仍核对项目环境身份；依赖导入已由同一解释器检查。
        else:
            check_environment()
        root = prepare_application(root)
        log_path.parent.mkdir(exist_ok=True)
        try:
            if log_path.stat().st_size >= 2 * 1024 * 1024:
                log_path.replace(log_path.with_suffix(".log.1"))
        except (FileNotFoundError, PermissionError):
            pass  # 首次启动、另一个入口已轮转或仍持有日志，继续正常打开或唤回。
        with _startup_stream(log_path) as log:
            sys.stdout = sys.stderr = log  # GUI 的后台采样另有独立管道。
            try:
                os.environ["AUTODL_APP_ROOT"] = str(root)
                from .electron_launcher import launch
                launch(sys.argv[1:])
            except Exception:
                traceback.print_exc()
                raise
    except Exception as exc:
        message = f"启动失败：{exc}\n详细信息：{log_path}"
        if os.name == "nt":
            ctypes.windll.user32.MessageBoxW(None, message, "Auto算力与训练调度", 16)
        elif streams[1] is not None:
            print(message, file=streams[1])
        raise SystemExit(1) from None
    finally:
        sys.stdout, sys.stderr = streams
        if previous_root is None:
            os.environ.pop("AUTODL_APP_ROOT", None)
        else:
            os.environ["AUTODL_APP_ROOT"] = previous_root


def monitor_main() -> None:
    if _version():
        return
    check_environment()
    prepare_application()
    from .main import main
    main()
