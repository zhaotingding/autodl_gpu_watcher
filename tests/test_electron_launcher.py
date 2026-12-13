"""Electron源码入口共用已选解释器，缺失依赖须给出安装指引。"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from autodl_watcher import electron_launcher, launcher


class ElectronLauncherTest(unittest.TestCase):
    def test_selected_python_and_data_root_reach_electron_without_foreign_python_path(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            runtime = checkout / "desktop/node_modules/electron/dist/autodl-watcher-desktop.exe"
            runtime.parent.mkdir(parents=True)
            runtime.touch()
            (runtime.parent / "version").write_text("45.3.2", encoding="utf-8")
            (runtime.parent / "autodl-electron-version").write_text("45.3.2", encoding="utf-8")
            data = checkout.resolve() / "personal"
            with patch.object(electron_launcher, "source_root", return_value=checkout), \
                 patch.object(electron_launcher.sys, "platform", "win32"), \
                 patch.object(launcher, "project_python", return_value="C:/project-env/python.exe"), \
                 patch.dict(os.environ, {"AUTODL_APP_ROOT": str(data), "PYTHONHOME": "foreign", "ELECTRON_RUN_AS_NODE": "1"}), \
                 patch.object(electron_launcher, "_run_desktop", return_value=0) as run:
                self.assertEqual(electron_launcher.launch(["--debug"]), 0)
            command = run.call_args.args[0]
            self.assertEqual(command, [str(runtime), str(checkout / "desktop"), "--debug"])
            environment = run.call_args.kwargs["env"]
            self.assertEqual(environment["AUTODL_PYTHON"], "C:/project-env/python.exe")
            self.assertEqual(environment["AUTODL_APP_ROOT"], str(data))
            self.assertEqual(environment["PYTHONNOUSERSITE"], "1")
            self.assertNotIn("PYTHONHOME", environment)
            self.assertNotIn("ELECTRON_RUN_AS_NODE", environment)

    def test_windows_runtime_marker_and_legacy_pe_are_checked_before_spawn(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            dist = checkout / "desktop/node_modules/electron/dist"
            dist.mkdir(parents=True)
            (dist / "autodl-watcher-desktop.exe").touch()
            marker = dist / "autodl-electron-version"
            (dist / "version").write_text("45.3.2\n", encoding="utf-8")
            with patch.object(electron_launcher, "source_root", return_value=checkout), \
                    patch.object(electron_launcher.sys, "platform", "win32"), \
                    patch.object(electron_launcher, "_windows_file_version", return_value="45.3.2") as version, \
                    patch.object(electron_launcher, "_run_desktop", return_value=0) as run:
                electron_launcher.launch()
                version.assert_called_once()
                self.assertFalse(marker.exists())
                version.return_value = "45.2.0"
                with self.assertRaisesRegex(RuntimeError, "setup-runtime"):
                    electron_launcher.launch()
                marker.write_text("45.2.0", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "setup-runtime"):
                    electron_launcher.launch()
                (dist / "version").unlink()
                with self.assertRaisesRegex(RuntimeError, "setup-runtime"):
                    electron_launcher.launch()
                run.assert_called_once()

    def test_missing_runtime_reports_repo_install_command_without_spawning(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            stock_runtime = checkout / "desktop/node_modules/electron/dist/electron.exe"
            stock_runtime.parent.mkdir(parents=True)
            stock_runtime.touch()
            with patch.object(electron_launcher, "source_root", return_value=checkout), \
                 patch.object(electron_launcher.sys, "platform", "win32"), \
                 patch.object(electron_launcher, "_run_desktop") as run:
                with self.assertRaisesRegex(RuntimeError, "npm.cmd run setup-runtime --prefix desktop"):
                    electron_launcher.launch()
                run.assert_not_called()

    def test_electron_failure_is_not_reported_as_successful_source_start(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            runtime = checkout / "desktop/node_modules/electron/dist/autodl-watcher-desktop.exe"
            runtime.parent.mkdir(parents=True)
            runtime.touch()
            (runtime.parent / "version").write_text("45.3.2", encoding="utf-8")
            (runtime.parent / "autodl-electron-version").write_text("45.3.2", encoding="utf-8")
            with patch.object(electron_launcher, "source_root", return_value=checkout), \
                 patch.object(electron_launcher.sys, "platform", "win32"), \
                 patch.object(electron_launcher, "_run_desktop", return_value=3):
                with self.assertRaisesRegex(RuntimeError, "状态码3"):
                    electron_launcher.launch()
