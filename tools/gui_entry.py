"""轻量启动器调用的源码入口；启动逻辑统一在包内。"""
import os
from pathlib import Path
import sys

CHECKOUT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CHECKOUT / "src"))


def main():
    from autodl_watcher.launcher import gui_main
    root = Path(os.environ.get("AUTODL_APP_ROOT", CHECKOUT))
    gui_main(root=root)  # 保留失败退出码，供轻量启动器报告环境或启动错误。


if __name__ == "__main__":
    main()
