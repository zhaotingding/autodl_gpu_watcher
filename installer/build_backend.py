"""在现有项目Conda环境构建安装包需要的Python后台目录。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from autodl_watcher.launcher import check_environment, child_environment


def main():
    check_environment()
    build = ROOT / "installer/dist/backend-build"
    build.mkdir(parents=True, exist_ok=True)
    # --clean 重算分析，onedir 的 COLLECT 只替换本构建拥有的后台输出。
    command = [sys.executable, "-s", "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--console",
        "--name", "autodl-backend", "--distpath", str(ROOT / "installer/dist/backend"),
        "--workpath", str(build / "build"), "--specpath", str(build), "--paths", str(ROOT / "src"),
        "--collect-data", "playwright", "--collect-data", "autodl_watcher",
        "--add-data", str(ROOT / "src/autodl_watcher/remote_probe.py") + ";autodl_watcher"]
    command.extend(("--exclude-module", "tkinter"))
    command.append(str(ROOT / "installer/backend_entry.py"))
    subprocess.run(command, cwd=ROOT, env=child_environment(ROOT), check=True)
    print("安装版后台已生成 " + str(ROOT / "installer/dist/backend/autodl-backend"))


if __name__ == "__main__":
    main()
