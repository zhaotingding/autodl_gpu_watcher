"""轻量启动器调用的源码入口；启动逻辑统一在包内。"""
import json
import os
from pathlib import Path
import subprocess
import sys

CHECKOUT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CHECKOUT / "src"))


def launch_checked(root, arguments):
    from autodl_watcher.launcher import check_environment, child_environment

    # 直接沿用已激活并通过预检的解释器及环境变量，避免再次调用 Conda。
    if "--legacy-tk" in arguments:
        raise RuntimeError("旧 Tk 界面已退役。移除 --legacy-tk 即可启动 Electron。")
    checked = check_environment()
    env = child_environment(root)
    env["AUTODL_PREFLIGHT_PYTHON"] = checked["python"]
    for key in ("TEMP", "TMP"):
        original = env.pop("AUTODL_LAUNCHER_" + key, None)
        if original is None:
            continue  # 兼容尚未传入 TMP 标记的旧启动器。
        if original:
            env[key] = original
        else:
            env.pop(key, None)
    process = subprocess.Popen(
        [sys.executable, "-s", str(CHECKOUT / "tools/gui_entry.py"), *arguments],
        cwd=CHECKOUT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, close_fds=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    print(json.dumps({"environment": checked["environment"], "pid": process.pid}))


def main():
    from autodl_watcher.launcher import gui_main
    root = Path(os.environ.get("AUTODL_APP_ROOT", CHECKOUT))
    if sys.argv[1:2] == ["--launch-checked"]:
        try:
            launch_checked(root, sys.argv[2:])
        except (RuntimeError, OSError) as exc:
            raise SystemExit(str(exc)) from None
        return
    gui_main(root=root)  # 保留失败退出码，供轻量启动器报告环境或启动错误。


if __name__ == "__main__":
    main()
