"""源码双击的启动权、真实退出码和窗口确认。使用隔离资料根，不操作用户窗口。"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from autodl_watcher import windows_activation as activation


@unittest.skipUnless(os.name == "nt", "Windows 单实例启动交接")
class WindowsActivationTest(unittest.TestCase):
    def test_electron_and_second_launcher_append_without_overwriting_each_other(self):
        from autodl_watcher.launcher import _startup_stream
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "startup.log"
            with _startup_stream(path) as primary:
                print("第一份启动", file=primary, flush=True)
                with _startup_stream(path) as secondary:
                    print("另一份已请求唤回", file=secondary, flush=True)
                subprocess.run([sys.executable, "-c", "import os; os.write(1,b'child ready\\n')"],
                               stdout=primary, stderr=primary, check=True)
            self.assertEqual(path.read_text(encoding="utf-8").splitlines(), ["第一份启动", "另一份已请求唤回", "child ready"])

    def test_waiting_caller_uses_the_live_pid_and_starts_no_second_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = dict(os.environ, AUTODL_APP_ROOT=str(root))
            # 用本用例自己的子进程维持首窗出现前的等待，不启动实际浏览器。
            script = ("from pathlib import Path\nimport os,time\n"
                      "with open('started','a') as f: print(os.getpid(),file=f)\n"
                      "end=time.monotonic()+8\nwhile not Path('finish').exists() and time.monotonic()<end: time.sleep(.02)")
            entered, visible = threading.Event(), threading.Event()
            def show(pid):
                self.assertEqual(str(pid), (root / "started").read_text().strip())
                entered.set()
                return "已唤回主窗口" if visible.is_set() else False
            with (root / "launch.log").open("w", encoding="utf-8") as log, ThreadPoolExecutor(2) as pool, \
                 patch.object(activation, "_show_main_window", side_effect=show):
                def launch():
                    return activation.launch_or_activate([sys.executable, "-B", "-s", "-c", script], cwd=root,
                                                         env=env, stdout=log, stderr=log)
                first = pool.submit(launch)
                try:
                    until = time.monotonic() + 4
                    while not (root / "started").exists() and time.monotonic() < until:
                        time.sleep(.02)
                    self.assertTrue((root / "started").exists())
                    second = pool.submit(launch)
                    self.assertTrue(entered.wait(2))
                    self.assertFalse(second.done())
                    visible.set()
                    self.assertEqual(second.result(timeout=3), 0)
                    self.assertFalse(first.done())
                    self.assertEqual(len((root / "started").read_text().splitlines()), 1)
                finally:
                    (root / "finish").touch()
                self.assertEqual(first.result(timeout=3), 0)

    def test_a_genuine_exit_two_and_an_unconfirmed_lock_are_not_success(self):
        with tempfile.TemporaryDirectory() as directory:
            with (Path(directory) / "startup.log").open("w", encoding="utf-8") as stream:
                options = dict(cwd=directory, env=dict(os.environ, AUTODL_APP_ROOT=directory),
                               stdout=stream, stderr=stream)
                for code in (2, 7):
                    self.assertEqual(activation.launch_or_activate(
                        [sys.executable, "-c", f"raise SystemExit({code})"], **options), code)
                with self.assertRaisesRegex(RuntimeError, "未取得.*锁"):
                    activation.launch_or_activate([sys.executable, "-c", "raise SystemExit(73)"], **options)

    def test_junction_lookup_tries_the_absolute_title_and_the_resolved_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            alias = base / "junction" / ".ui/electron"
            real = base / "physical" / ".ui/electron"
            user = Mock()
            user.GetWindowThreadProcessId.side_effect = lambda hwnd, pid: setattr(pid._obj, "value", 17)
            with patch.object(activation, "_api", return_value=(None, user, None)), \
                    patch.object(Path, "resolve", return_value=real):
                for title in (alias, real):
                    user.FindWindowExW.side_effect = lambda parent, child, cls, name: 8 if name == str(title) else 0
                    self.assertEqual(activation._chromium_owner(alias), 17)
                user.FindWindowExW.side_effect = None
                user.FindWindowExW.return_value = 0
                self.assertEqual(activation._chromium_owner(alias), 0)

    def test_foreground_denial_flashes_only_a_still_owned_visible_window(self):
        pid, hwnd = 100, 300
        user = Mock()
        user.EnumWindows.side_effect = lambda visit, _: visit(hwnd, 0)
        user.GetClassNameW.side_effect = lambda h, buf, n: setattr(buf, "value", "Chrome_WidgetWin_1")
        user.GetWindowTextW.side_effect = lambda h, buf, n: setattr(buf, "value", "Auto算力与训练调度")
        user.GetWindowThreadProcessId.side_effect = lambda h, v: setattr(v._obj, "value", pid if h == hwnd else 5)
        user.GetLastActivePopup.return_value = hwnd
        user.GetForegroundWindow.return_value = 500
        user.IsIconic.return_value = False
        user.IsWindowVisible.return_value = True
        with patch.object(activation, "_api", return_value=(None, user, lambda fn: fn)):
            self.assertIn("任务栏", activation._show_main_window(pid))
            user.FlashWindowEx.assert_called_once()
            user.FlashWindowEx.reset_mock()
            user.SetForegroundWindow.side_effect = lambda h: setattr(user.IsWindowVisible, "return_value", False)
            self.assertFalse(activation._show_main_window(pid))
            user.FlashWindowEx.assert_not_called()
