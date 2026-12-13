"""Electron桥接用临时资料及假worker验证；不连接真实平台、SSH或AI。"""
from dataclasses import asdict, replace
import argparse
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from autodl_watcher.desktop_backend import DesktopBackend, _json_value
from autodl_watcher.launcher import child_environment
from autodl_watcher.session import GPU_PREFIX, HOSTS_PREFIX, REPORT_PREFIX, SESSION_PREFIX
from autodl_watcher.training_config import TrainingServer
from autodl_watcher.yaml_settings import read_settings, write_settings


class DesktopBackendTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        shutil.copyfile(Path(__file__).parent / "fixtures/monitor.yaml", self.root / "config.yaml")
        self.backend = DesktopBackend(self.root, start_scheduler=False)
        self.credentials = patch("autodl_watcher.desktop_backend.ai_credentials.read", return_value="")
        self.credentials.start()

    def tearDown(self):
        self.backend.process = None
        self.backend.close()
        self.credentials.stop()
        self.temporary.cleanup()

    def test_first_snapshot_is_safe_serializable_and_does_not_start_business(self):
        state = self.backend.dispatch("snapshot")
        self.assertFalse(state["worker"]["running"])
        self.assertFalse(state["preferences"]["live"])
        self.assertEqual(state["servers"], [])
        self.assertEqual(state["theme"], "dark")
        self.assertEqual(state["platform"]["hosts"], [])
        self.assertEqual(state["app"]["python"], sys.executable)
        json.dumps(state, default=_json_value)
        probe = subprocess.run([sys.executable, "-s", "-c",
            "import sys; from autodl_watcher import desktop_backend, discovery, icon_assets; assert 'tkinter' not in sys.modules"],
            env=child_environment(self.root), capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(probe.returncode, 0, probe.stderr)  # 独立进程核对导入边界，不受Tk旧测试顺序影响。

    def test_theme_and_monitor_options_preserve_existing_preferences_and_secrets_are_not_returned(self):
        path = self.root / ".ui/preferences.yaml"
        write_settings(path, {"unknown": "keep", "ui": {"zoom": 1.1}, "poll": "120", "live": False})
        result = self.backend.dispatch("preferences.save", {"preferences": {"ui": {"theme": "light"}, "user": "本人"}})
        saved = read_settings(path)
        self.assertEqual(saved["unknown"], "keep")
        self.assertEqual(saved["ui"], {"zoom": 1.1, "theme": "light"})
        self.assertEqual(result["user"], "本人")
        self.assertNotIn("password", result["telemetry"])
        with self.assertRaises(argparse.ArgumentTypeError):
            self.backend.dispatch("preferences.save", {"preferences": {"poll": "0"}})
        self.assertEqual(read_settings(path), saved)

    def test_repeated_settings_snapshots_read_from_memory_after_save_import_and_reset(self):
        site = {"endpoint": "https://fixture.invalid/metrics", "auth_mode": "form", "password_auth": False}
        self.backend.save_preferences({"telemetry": site})
        original = self.backend.dispatch("icon.settings")
        self.backend.dispatch("icon.import", {"path": original["path"]})
        imported = self.backend.dispatch("icon.settings")
        self.assertNotEqual(imported["path"], original["path"])
        with patch.object(Path, "read_text", side_effect=AssertionError("设置轮询读盘")), \
             patch.object(Path, "is_file", side_effect=AssertionError("设置轮询查询文件")), \
             patch.object(Path, "exists", side_effect=AssertionError("设置轮询查询路径")):
            for _ in range(2):
                self.assertEqual(self.backend.snapshot("settings", section="icon")["icon"], imported)
                public = self.backend.snapshot("settings", section="monitor")["preferences"]["telemetry"]
                self.assertEqual(public["endpoint"], site["endpoint"])
                self.assertNotIn("password", public)
        self.assertEqual(self.backend.dispatch("icon.reset")["path"], original["path"])
        self.assertEqual(self.backend.snapshot("settings", section="icon")["icon"]["path"], original["path"])

    def test_public_preferences_project_only_the_theme_and_preserve_private_ui_values_on_disk(self):
        value = read_settings(self.backend.preference_path) if self.backend.preference_path.exists() else {}
        value["ui"] = {"theme": "dark", "zoom": 125, "api_key": "FIXTURE_UI_SECRET"}
        write_settings(self.backend.preference_path, value)
        saved = self.backend.save_preferences({"ui": {"theme": "light"}})
        self.assertEqual(saved["ui"], {"theme": "light"})
        for view in (self.backend.snapshot("settings", section="monitor"), self.backend.snapshot()):
            self.assertNotIn("FIXTURE_UI_SECRET", json.dumps(view, default=_json_value))
        self.assertEqual(read_settings(self.backend.preference_path)["ui"], {**value["ui"], "theme": "light"})

    def test_stop_finishing_does_not_allow_removal_until_the_full_log_read_settles(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from training_helpers import wait_training
        self.backend.save_server({"id": "one", "name": "第一台", "ssh_alias": "first"})
        self.backend.training.start("one", 60)
        state = self.backend.training.states["one"]
        card = {"key": "boot:1:2", "pid": 1, "alive": True, "log_path": "/logs/train.log", "log_identity": "1:42",
                "log_sources": [{"path": "/logs/train.log", "identity": "1:42"}]}
        state["snapshot"] = {"cards": [card]}
        entered, finish = Event(), Event()
        def read(_):
            entered.set()
            finish.wait(3)
            return {"path": card["log_path"], "content": "fixture"}
        params = {"server_id": "one", "confirmed": {"id": "one", "name": "第一台", "ssh_alias": "first"}}
        with patch.object(state["connection"], "read_log", side_effect=read), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.backend.dispatch, "training.log", {"server_id": "one", "task_key": card["key"]})
            try:
                self.assertTrue(entered.wait(1))
                self.backend.dispatch("training.stop", {"server_id": "one"})
                wait_training(self.backend.training)
                self.assertFalse(self.backend.training.stopping("one"))
                with self.assertRaisesRegex(ValueError, "原日志"):
                    self.backend.dispatch("servers.delete", params)
            finally:
                finish.set()
            self.assertEqual(pending.result(timeout=2)["text"], "fixture")
        self.assertEqual(self.backend.dispatch("servers.delete", params), {"deleted": "one"})

    def test_confirmed_removal_is_idle_only_atomic_and_preserves_unrelated_data(self):
        from training_helpers import wait_training
        self.backend.save_server({"id": "one", "name": "第一台", "ssh_alias": "first", "entry": "autodl-998-1"})
        self.backend.save_server({"id": "two", "name": "第二台", "ssh_alias": "second"})
        rows = read_settings(self.backend.server_path)
        rows[1]["custom_setting"] = "keep"
        rows[1].pop("internet_url")  # 其他连接的旧格式与未知键应原样保留。
        write_settings(self.backend.server_path, rows)
        before = self.backend.server_path.read_bytes()
        rules = self.backend.local / "training_rules.yaml"
        rules.write_text("archived: keep\n", encoding="utf-8")
        confirmed = {"id": "one", "name": "第一台", "ssh_alias": "first"}
        params = {"server_id": "one", "confirmed": confirmed}
        for scope in (None, True, {**confirmed, "ssh_alias": "changed"}):
            with self.subTest(scope=scope), self.assertRaisesRegex(ValueError, "确认"):
                self.backend.dispatch("servers.delete", {**params, "confirmed": scope})
        self.backend.training.start("one", 60)
        with self.assertRaisesRegex(ValueError, "停止"):
            self.backend.dispatch("servers.delete", params)
        self.backend.training.stop("one")
        wait_training(self.backend.training)
        with patch.dict(self.backend.training.states["one"], busy=True), self.assertRaisesRegex(ValueError, "检查"):
            self.backend.dispatch("servers.delete", params)
        with patch.object(self.backend.ai, "generating_for", return_value=True), self.assertRaisesRegex(ValueError, "规则"):
            self.backend.dispatch("servers.delete", params)
        with patch("autodl_watcher.desktop_backend.write_settings", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.backend.dispatch("servers.delete", params)
        self.assertEqual(self.backend.server_path.read_bytes(), before)
        self.assertIn("one", self.backend.training.states)
        self.assertEqual(self.backend.dispatch("servers.delete", params), {"deleted": "one"})
        self.assertEqual(read_settings(self.backend.server_path), [rows[1]])
        self.assertEqual(rules.read_text(encoding="utf-8"), "archived: keep\n")
        self.assertNotIn("one", self.backend.training.states)
        self.assertEqual([s["id"] for s in self.backend.snapshot("settings", section="servers")["servers"]], ["two"])

    def test_pin_changes_persist_without_registering_or_resetting_active_training(self):
        original = self.backend.dispatch("servers.save", {"server": {"name": "测试", "ssh_alias": "example"}})
        identifier = original["id"]
        self.backend.training.states[identifier]["active"] = True
        with patch.object(self.backend.training, "register") as register:
            result = self.backend.dispatch("servers.pin", {"server_id": identifier, "pinned": True})
        self.assertTrue(result["pinned"])
        register.assert_not_called()
        self.assertTrue(self.backend.training.status(identifier)["active"])
        self.assertTrue(read_settings(self.root / ".ui/servers.yaml")[0]["pinned"])

    def test_invalid_telemetry_does_not_save_unrelated_preferences_before_validation(self):
        self.backend.dispatch("preferences.save", {"preferences": {"user": "原用户"}})
        with self.assertRaises(ValueError):
            self.backend.dispatch("preferences.save", {"preferences": {
                "user": "新用户", "telemetry": {"endpoint": "invalid", "password_auth": True}}})
        self.assertEqual(self.backend.preferences["user"], "原用户")
        self.assertEqual(read_settings(self.backend.preference_path)["user"], "原用户")

    def test_source_launch_cannot_export_shortcut_for_unknown_or_global_executable(self):
        with patch.dict(os.environ, {"AUTODL_LAUNCHER_EXE": ""}):
            with self.assertRaisesRegex(ValueError, "轻量启动器"):
                self.backend.dispatch("icon.shortcut", {"path": str(self.root / "demo.lnk")})

    def test_model_pricing_and_credential_saves_own_only_their_fields(self):
        self.backend.dispatch("ai.save", {"settings": {"model": "fixture-model"}})
        data = read_settings(self.backend.ai.path)
        data.update(extra_field="keep", prompt="从磁盘保留")
        write_settings(self.backend.ai.path, data)
        scope = {"model": data["model"], "base_url": data["base_url"]}
        self.backend.dispatch("ai.save", {"settings": {"pricing": {**scope, "input": 0, "currency": "CNY"}}})
        with patch("autodl_watcher.desktop_backend.ai_credentials.save") as store:
            self.backend.dispatch("ai.save_key", {"base_url": scope["base_url"], "key": "fixture"})
            store.assert_called_once_with(scope["base_url"], "fixture")
            with self.assertRaisesRegex(ValueError, "密钥归属"):
                self.backend.dispatch("ai.save_key", {"base_url": "https://other.invalid", "key": "fixture"})
        saved = read_settings(self.backend.ai.path)
        self.assertEqual((saved["pricing"]["input"], saved["pricing"]["currency"]), (0, "CNY"))
        self.assertEqual((saved["extra_field"], saved["prompt"]), ("keep", "从磁盘保留"))
        self.assertNotIn("key", saved)

    def test_restored_live_option_requires_this_account_target_and_action(self):
        entry = "autodl-203-1"
        self.backend.preferences.update(live=True, entry=entry, user="本人")
        self.backend.hosts = [{"entry": entry, "eligibility": "可开机", "can_start": True}]
        self.backend.power_account = {"tenant_uuid": "org", "user_uuid": "one"}
        plan = self.backend.dispatch("monitor.plan", {"entry": entry})
        with patch.object(self.backend, "_launch") as launch:
            for change in ({"account": {"tenant_uuid": "org", "user_uuid": "other"}}, {"instance_uuid": "other"},
                           {"convert_no_gpu": True}):
                with self.assertRaisesRegex(ValueError, "重新核对"):
                    self.backend.dispatch("monitor.start", {"entry": entry, "confirmed_power": {**plan, **change}})
            launch.assert_not_called()
            self.backend.dispatch("monitor.start", {"entry": entry, "confirmed_power": plan})
            cmd = launch.call_args.args[1]
            self.assertEqual(json.loads(cmd[cmd.index("--confirmed-power") + 1]), plan)

    def test_account_switch_is_detected_before_sending_either_power_request(self):
        from autodl_watcher.collectors.platform import PlatformBrowserCollector, PowerConfirmationError
        collector = PlatformBrowserCollector(self.backend.config.platform)
        collector._context, collector._authorization = Mock(), "fixture"
        collector.confirmed_power = {"account": {"user_uuid": "first", "tenant_uuid": "org"},
                                     "instance_uuid": "fixture", "mode": "gpu", "convert_no_gpu": True,
                                     "release_candidates": [{"entry": "mock", "instance_uuid": "fixture"}]}
        with patch.object(collector, "account_reference", return_value={"user_uuid": "other", "tenant_uuid": "org"}), \
             patch.object(collector, "_api_response") as post:
            for action in ("power_on", "power_off"):
                with self.assertRaisesRegex(PowerConfirmationError, "账号与本次电源确认不同"):
                    collector.post_api_json("/api/v2/instance/" + action, {"instance_uuid": "fixture", "start_mode": "gpu"})
            with self.assertRaisesRegex(PowerConfirmationError, "未列入"):
                collector.post_api_json("/api/v2/instance/power_off", {"instance_uuid": "appeared-later"})
            post.assert_not_called()

    def test_reopening_armed_profile_only_runs_auto_rule_after_user_starts_ssh(self):
        from test_training import snapshot as ssh_sample
        from test_training_ai import CONFIG, RESULT, SOURCE
        from training_helpers import wait_training
        self.backend.save_server({"id": "ssh", "name": "恢复的服务器", "ssh_alias": "fixture"})
        self.backend.save_preferences({"live": True, "convert_no_gpu": True})
        write_settings(self.backend.ai.path, {**CONFIG, "auto_generate": True})
        self.backend.close()
        self.backend = DesktopBackend(self.root, start_scheduler=False)
        training = self.backend.training
        connection = training.states["ssh"]["connection"]
        with patch.object(connection, "collect", return_value=ssh_sample(SOURCE)) as ssh, \
                patch.object(connection, "check_health", return_value={}), \
             patch.object(self.backend.ai, "analyzer", return_value={"profile": RESULT}) as ai, \
             patch.object(self.backend, "_launch") as platform:
            training.tick()
            self.backend.snapshot(view="server", server_id="ssh")
            self.assertTrue(self.backend.preferences["live"] and self.backend.ai.config["auto_generate"])
            ssh.assert_not_called()
            ai.assert_not_called()
            self.backend.dispatch("training.start", {"server_id": "ssh", "interval": 120})
            training.tick()
            wait_training(training)
            training.tick()
            deadline = time.monotonic() + 3
            while self.backend.ai.busy and time.monotonic() < deadline:
                time.sleep(.01)
            training.tick()
            wait_training(training)
            self.assertEqual(training.snapshot("ssh")["cards"][0]["progress"]["epoch"], 2)
            self.backend.snapshot(view="server", server_id="ssh")
            ssh.assert_called_once()
            ai.assert_called_once()
            platform.assert_not_called()

    def test_restarted_ssh_waits_for_a_new_sample_before_auto_generating(self):
        from test_training import snapshot
        from training_helpers import wait_training
        self.backend.save_server({"id": "ssh", "name": "训练机", "ssh_alias": "fixture"})
        training = self.backend.training
        training.start("ssh", 60)
        training.receive(("ssh", 0, snapshot("上次运行"), ""))
        wait_training(training)
        training.stop("ssh")
        wait_training(training)
        self.backend.ai.config.update(auto_generate=True, model="fixture")
        training.start("ssh", 60)
        with patch.object(self.backend.ai, "generate") as generate:
            self.backend.ai.tick()
            generate.assert_not_called()
            self.assertIsNone(training.status("ssh")["last_sample_at"])
            self.assertIn("上次运行", training.snapshot("ssh")["cards"][0]["details"])
            training.reparse("ssh")
            wait_training(training)
            self.backend.ai.tick()
            generate.assert_not_called()
            training.receive(("ssh", training.status("ssh")["generation"], snapshot("本次运行"), ""))
            wait_training(training)
            self.backend.ai.tick()
            generate.assert_called_once()
            self.assertEqual(generate.call_args.args[2], "本次运行")
            wait_training(training)

    def test_pending_connection_does_not_relabel_active_ssh_data(self):
        from training_helpers import wait_training
        self.backend.save_server({"id": "ssh", "name": "原服务器", "ssh_alias": "old", "project": "/original"})
        self.backend.training.start("ssh", 60)
        self.backend.save_server({"id": "ssh", "name": "新服务器", "ssh_alias": "new", "project": "/next", "pinned": True})
        page = self.backend.snapshot("server", server_id="ssh")["servers"][0]
        saved = self.backend.snapshot("settings", section="servers")["servers"][0]
        self.assertEqual((page["name"], page["ssh_alias"], page["project"]), ("原服务器", "old", "/original"))
        self.assertTrue(page["pinned"])
        self.assertEqual((saved["name"], saved["ssh_alias"]), ("新服务器", "new"))
        self.backend.training.stop("ssh")
        wait_training(self.backend.training)
        self.backend.training.start("ssh", 60)
        page = self.backend.snapshot("server", server_id="ssh")["servers"][0]
        self.assertEqual((page["name"], page["ssh_alias"], page["project"]), ("新服务器", "new", "/next"))

    def test_ico_import_keeps_authored_frames_and_reset_preserves_original_file(self):
        import autodl_watcher
        original = Path(autodl_watcher.__file__).with_name("default.ico")
        result = self.backend.dispatch("icon.import", {"path": str(original)})
        saved = Path(result["path"])
        self.assertEqual(saved.read_bytes(), original.read_bytes())
        self.assertTrue(self.backend.icon_changed)
        restored = self.backend.dispatch("icon.reset")
        self.assertEqual(Path(restored["path"]), original)
        self.assertTrue(saved.exists())  # 恢复默认只改选择，不删除旧自定义图标或快捷方式资源。

    def test_worker_protocol_preserves_last_good_gpu_data_and_bounded_realtime_output(self):
        self.backend.accept_line(HOSTS_PREFIX + json.dumps([["autodl-203-1", "0/2", "可开机"]]))
        self.assertFalse(self.backend.hosts[0]["can_start"])  # 旧三列仍能展示，无布尔证据不能开启电源。
        self.backend.accept_line(HOSTS_PREFIX + json.dumps([["autodl-203-1", "0/2", "已验证的目标", True]]))
        self.backend.accept_line(HOSTS_PREFIX + json.dumps([["autodl-203-1", "1/2", None]]))
        self.assertEqual(self.backend.hosts[0]["eligibility"], "已验证的目标")
        self.assertTrue(self.backend.hosts[0]["can_start"])
        self.backend.accept_line(SESSION_PREFIX + json.dumps({"status": "valid", "message": "已核验", "checked_at": "now"}))
        good = {"samples": [{"host": "gpu-203", "gpu_index": 0}], "collected_at": "old-time"}
        self.backend.accept_line(GPU_PREFIX + json.dumps(good))
        self.backend.accept_line(GPU_PREFIX + json.dumps({"samples": [], "error": "HTTP失败"}))
        self.assertEqual(self.backend.gpu_snapshot["samples"], good["samples"])
        self.assertEqual(self.backend.gpu_snapshot["collected_at"], "old-time")
        self.backend.accept_line(REPORT_PREFIX + json.dumps({"level": "success", "lines": ["监控正常", "用户甲"]}))
        self.assertEqual(self.backend.status, "监控正常")
        for number in range(2100):
            self.backend.accept_line(f"line {number}\n")
        self.assertEqual(len(self.backend.logs), 2000)
        self.assertEqual(self.backend.logs[-1]["text"], "line 2099")

    def test_scoped_platform_filters_before_paging_and_does_not_read_training_or_secrets(self):
        entries = ("autodl-201-1", "autodl-203-1")
        self.backend.save_server({"id": "ssh", "name": "项目", "ssh_alias": "demo"})
        self.backend.accept_line(HOSTS_PREFIX + json.dumps([[entry, "1/2", None] for entry in entries]))
        self.backend.accept_line(GPU_PREFIX + json.dumps({"samples": [
            {"host": entry, "gpu_index": index, "util_pct": util, "memory_used_mb": 100,
             "memory_total_mb": 1000, "observed_at": "2026-11-20T12:30:00"}
            for entry, util in zip(entries, (13, 72)) for index in (0, 1)]}))
        with patch.object(self.backend.training, "snapshot", side_effect=AssertionError), \
             patch.object(self.backend, "_ai_settings", side_effect=AssertionError):
            filters = {"gpu_index": 0, "page_size": 1, "page": 2}
            result = self.backend.dispatch("snapshot", {"view": "platform", "filters": filters})["platform"]
            self.assertEqual((result["pages"], result["matched"], result["entries"]), (2, 2, list(entries)))
            host, = result["hosts"]
            self.assertEqual((host["entry"], host["rows"][0]["util_pct"]), (entries[1], 72))
            filters.update(entry=entries[1])
            result = self.backend.snapshot(view="platform", filters=filters)["platform"]
            self.assertEqual((result["page"], result["matched"], result["indices"]), (1, 1, [0, 1]))
            shell = self.backend.snapshot(view="shell")
            self.assertFalse({"logs", "log_batch", "platform", "ai"} & shell.keys())

    def test_only_selected_server_details_and_visible_log_delta_are_transferred(self):
        for identifier in ("a", "b"):
            self.backend.save_server({"id": identifier, "name": "同名", "ssh_alias": identifier})
            self.backend.training.states[identifier]["snapshot"] = {"tasks": ["探针原日志"],
                "cards": [{"key": identifier, "details": "训练原文", "status": "运行中"}]}
        state = self.backend.snapshot(view="server", server_id="b")
        a, b = state["servers"]
        self.assertNotIn("snapshot", a)
        self.assertNotIn("tasks", b["snapshot"])
        self.assertEqual(b["snapshot"]["cards"], [{"key": "b", "status": "运行中"}])
        self.backend.training.states["b"]["snapshot"]["cards"].append({"key": "old", "history": True, "details": "旧原文"})
        visible = self.backend.snapshot(view="server", server_id="b")["servers"][1]["snapshot"]
        self.assertEqual((visible["history_count"], len(visible["cards"])), (1, 1))
        history = self.backend.snapshot(view="server", server_id="b", show_history=True)["servers"][1]["snapshot"]
        self.assertEqual(history["cards"][-1], {"key": "old", "history": True})
        for i in range(40):
            self.backend._append(str(i))
        preview = self.backend.snapshot(view="platform")["log_batch"]
        self.assertEqual(len(preview["lines"]), 30)
        self.assertNotIn("log_batch", self.backend.snapshot(view="platform", show_log=False))
        self.backend._append("新样本")
        delta = self.backend.snapshot(view="logs", log_after=preview["cursor"])["log_batch"]
        self.assertFalse(delta["reset"])
        self.assertEqual([row["text"] for row in delta["lines"]], ["新样本"])
        self.assertEqual(len(self.backend.snapshot(view="logs")["log_batch"]["lines"]), 41)

    def test_monitor_stops_only_owned_worker_and_requires_valid_selection(self):
        self.backend.config = replace(self.backend.config,
            telemetry=replace(self.backend.config.telemetry, endpoint="https://gpu.example.invalid/api/latest"))
        with self.assertRaises(ValueError):
            self.backend.dispatch("monitor.start", {"entry": "", "user": "user"})
        self.backend.preferences.update(entry="autodl-203-1", user="user", live=True)
        with patch.object(self.backend, "_launch") as launch:
            self.backend.dispatch("monitor.start")
        command = launch.call_args.args[1]
        self.assertIn("--monitor-only", command)  # 未核验入口维持既有只读门控。
        self.assertNotIn("--live", command)
        self.assertEqual(command[0], sys.executable)
        self.backend.process, self.backend.job = Mock(), "monitor"
        with patch.object(self.backend.training, "stop_all") as training_stop:
            self.backend.dispatch("monitor.stop")
        self.assertTrue(self.backend.stop_file.exists())
        training_stop.assert_not_called()

    def test_rejected_start_preserves_stop_request_until_worker_exits(self):
        self.backend.preferences.update(entry="autodl-203-1", user="user")
        self.backend.process, self.backend.job = Mock(), "monitor"
        self.backend.dispatch("monitor.stop")
        with self.assertRaisesRegex(ValueError, "已有平台任务"):
            self.backend.dispatch("monitor.start")
        self.assertTrue(self.backend.stop_file.exists())

        # 前一个 worker 结束后，下一次真正受理的启动才可以清理停止信号。
        self.backend.process = None
        self.backend._popen = Mock(return_value=Mock())
        with patch("autodl_watcher.desktop_backend.threading.Thread"):
            self.backend.dispatch("monitor.start")
        self.assertFalse(self.backend.stop_file.exists())
        self.backend._popen.assert_called_once()

    def test_running_monitor_uses_its_actual_entry_and_period_after_settings_change(self):
        self.backend._popen = Mock(return_value=Mock())
        with patch("autodl_watcher.desktop_backend.threading.Thread"):
            self.backend.dispatch("monitor.start", {"entry": "autodl-203-1", "user": "user", "poll": 120})
        self.backend.save_preferences({"poll": "600", "entry": "autodl-203-2"})
        snapshot = self.backend.snapshot("platform")
        self.assertEqual(snapshot["worker"]["monitor"], {"entry": "autodl-203-1", "poll": 120})
        self.assertEqual(float(snapshot["preferences"]["poll"]), 600)

    def test_invalid_session_or_new_login_clears_previous_account_resources(self):
        def seed():
            self.backend.accept_line(HOSTS_PREFIX + json.dumps([["autodl-203-1", "1/2", "可开机", True]]))
            self.backend.accept_line(SESSION_PREFIX + json.dumps({
                "status": "valid", "message": "已核验", "account": {"user_uuid": "one"},
                "release_candidates": [{"instance_uuid": "fixture"}]}))
            self.backend.accept_line(GPU_PREFIX + json.dumps({"samples": [{"host": "gpu-203", "gpu_index": 0}]}))

        seed()
        self.backend.accept_line(SESSION_PREFIX + json.dumps({"status": "unknown", "message": "暂时超时"}))
        self.assertEqual(self.backend.snapshot("platform")["platform"]["gpu_count"], 1)
        self.backend.accept_line(SESSION_PREFIX + json.dumps({"status": "invalid", "message": "会话失效"}))
        self.backend.accept_line(GPU_PREFIX + json.dumps({"samples": [{"host": "gpu-203", "gpu_index": 0}]}))
        self.assertEqual(self.backend.snapshot("platform")["platform"]["entries"], [])
        self.assertEqual(self.backend.gpu_snapshot["samples"], [])
        self.assertIsNone(self.backend.power_account)
        self.assertEqual(self.backend.release_candidates, [])
        seed()
        self.backend._popen = Mock(return_value=Mock())
        with patch("autodl_watcher.desktop_backend.threading.Thread"):
            self.backend.dispatch("login.start")
        self.assertEqual(self.backend.hosts, [])
        self.assertEqual(self.backend.gpu_snapshot["samples"], [])
        self.assertIsNone(self.backend.power_account)

    def test_login_finish_writes_newline_and_shutdown_keeps_unfinished_login_visible(self):
        process = Mock(stdin=io.StringIO())
        process.poll.return_value = None
        self.backend.process, self.backend.job = process, "login"
        self.backend.dispatch("login.finish")
        self.backend.dispatch("login.finish")
        self.assertEqual(process.stdin.getvalue(), "\n")
        self.assertTrue(self.backend.snapshot("platform")["worker"]["login_finishing"])
        self.assertIn("正在关闭", self.backend.session["message"])
        with self.assertRaisesRegex(ValueError, "完成登录"):
            self.backend.dispatch("shutdown")
        self.assertFalse(self.backend.closing)
        process.terminate.assert_not_called()

    def test_ai_generation_needs_confirmed_current_task_and_associated_log(self):
        server = TrainingServer("demo", "测试", "example")
        self.backend.save_server(asdict(server))
        card = {"key": "boot:1:2", "pid": 1, "alive": True, "log_path": "/project/log.txt", "log_identity": "dev:inode",
                "log_sources": [{"path": "/project/log.txt", "identity": "dev:inode"}]}
        self.backend.training.states["demo"]["snapshot"] = {"cards": [card]}
        with patch.object(self.backend.ai, "generate", return_value="identity") as generate, \
             patch.object(self.backend.training, "reparse") as reparse:
            with self.assertRaisesRegex(ValueError, "确认"):
                self.backend.dispatch("ai.generate", {"server_id": "demo", "task_key": card["key"], "source": "train"})
            with self.assertRaisesRegex(ValueError, "日志不属于"):
                self.backend.dispatch("ai.generate", {"server_id": "demo", "task_key": card["key"], "log_path": "/other", "confirmed": True})
            generate.assert_not_called()
            request = {"server_id": "demo", "task_key": card["key"], "source": "train", "confirmed": True,
                       "log_identity": card["log_identity"], "confirmed_settings": {**{
                           k: self.backend.ai.config[k] for k in ("base_url", "model", "protocol", "service_tier")}, "max_output_tokens": 4096}}
            with self.assertRaisesRegex(ValueError, "来源或模型"):
                self.backend.dispatch("ai.generate", dict(request, log_identity="changed"))
            with patch.dict(card, alive=False, history=True), self.assertRaisesRegex(ValueError, "存活"):
                self.backend.dispatch("ai.generate", request)
            generate.assert_not_called()
            self.backend.dispatch("ai.generate", request)
            generate.assert_called_once()
            reparse.assert_called_once_with("demo")

    def test_log_read_uses_prepared_existing_connection_and_returns_redacted_full_source(self):
        server = TrainingServer("demo", "测试", "example")
        self.backend.save_server(asdict(server))
        card = {"key": "boot:1:2", "pid": 1, "alive": True, "log_path": "/project/log.txt", "log_identity": "dev:inode"}
        self.backend.training.states["demo"]["snapshot"] = {"cards": [card]}
        with patch.object(self.backend.training, "prepare_log_read", return_value=lambda: {
            "path": card["log_path"], "size": 30000, "content": "a" * 20000 + "\npassword=private-value"}) as prepare:
            result = self.backend.dispatch("training.log", {"server_id": "demo", "task_key": card["key"]})
        prepare.assert_called_once()
        self.assertGreater(result["characters"], 20000)
        self.assertNotIn("private-value", result["text"])
        self.assertEqual(result["path"], card["log_path"])

    def test_log_secrets_do_not_reappear_in_card_metadata_or_error_previews(self):
        from test_training import snapshot
        self.backend.save_server({"id": "s", "name": "测试", "ssh_alias": "example"})
        line = 'RuntimeError: {"Authorization": "Basic private-value", "password": "private-value"}\nAuthorization: Token private-value'
        state = self.backend.training.states["s"]
        state["snapshot"] = state["tracker"].update(snapshot(line))
        card = state["snapshot"]["cards"][0]
        request = {"server_id": "s", "task_key": card["key"]}
        cached = self.backend.dispatch("training.log", dict(request, full=False))
        with patch.object(self.backend.training, "prepare_log_read", return_value=lambda: {
                "path": card["log_path"], "size": len(line), "content": line}):
            full = self.backend.dispatch("training.log", request)
        for response in (cached, full, self.backend.snapshot("server", server_id="s"), self.backend.snapshot()):
            self.assertNotIn("private-value", json.dumps(response, default=_json_value))
        self.assertIn("已隐藏", full["text"])
        self.assertIn("private-value", card["details"])  # 脱敏只发生在展示边界，原始解析证据仍在。

    def test_auto_rule_save_failure_pauses_without_a_second_attempt(self):
        from test_training import snapshot as fixture_sample
        server = TrainingServer("auto-fixture", "Fixture", "unused")
        self.backend.training.register(server)
        state = self.backend.training.states[server.id]
        state.update(active=True, last_sample_at=time.time(), snapshot=state["tracker"].update(fixture_sample()))
        ai = self.backend.ai
        ai.config.update(auto_generate=True, model="fixture")
        with patch.object(ai, "generate", side_effect=OSError("规则库只读")) as generate:
            ai.tick()
            ai.tick()
        generate.assert_called_once()
        self.assertIn("规则库只读", ai.store.error)
        self.assertFalse(ai.busy)

    def test_shortcut_uses_the_selected_launcher_environment_and_conda_manager(self):
        manager = self.root / "Conda install" / "conda.exe"
        manager.parent.mkdir()
        manager.touch()
        executable = self.root / "AutoDLWatcher.exe"
        executable.touch()
        target = self.root / "桌面入口.lnk"
        with patch.dict(os.environ, AUTODL_LAUNCHER_EXE=str(executable), AUTODL_CONDA_ENV="auto-gpu",
                        AUTODL_CONDA_EXE=str(manager)), patch("autodl_watcher.desktop_backend.save_shortcut") as save:
            self.backend.dispatch("icon.shortcut", {"path": str(target)})
            self.assertEqual(save.call_args.args[:2], (target, executable))
            self.assertEqual(save.call_args.kwargs["arguments"], ["--env", "auto-gpu", "--conda", str(manager)])
            with patch.dict(os.environ, AUTODL_CONDA_ENV="base"), self.assertRaises(ValueError):
                self.backend.dispatch("icon.shortcut", {"path": str(target)})
            save.assert_called_once()

    def test_shutdown_settles_an_inflight_rule_without_ui_polling(self):
        import threading
        from test_training_ai import RESULT, SOURCE
        from test_training_ai_usage import CONFIG_PRICE
        from autodl_watcher.training_ai import interrupted_call, settings
        started, release = threading.Event(), threading.Event()
        def analyze(config, source, pid, control=None):
            started.set()
            release.wait(3)
            return {"profile": RESULT, "call": interrupted_call(settings(CONFIG_PRICE), time.time())}
        ai = self.backend.ai
        ai.analyzer = analyze
        server = TrainingServer("fixture", "Fixture", "unused")
        ai.generate(server, {"key": "boot:10:20", "pid": 10, "log_path": "/fixture/train.log"}, SOURCE, CONFIG_PRICE)
        self.assertTrue(started.wait(1))
        closer = threading.Thread(target=self.backend.close)
        closer.start()
        try:
            self.assertTrue(closer.is_alive())
        finally:
            release.set()
            closer.join(5)
        self.assertFalse(closer.is_alive())
        self.assertTrue(self.backend.closed)
        self.assertEqual(len(ai.usage.records()), 1)

    def test_discovery_is_cancelled_without_waiting_for_a_remote_response(self):
        self.backend._launch("discover", [sys.executable, "-B", "-c", "import time;time.sleep(90)"])
        worker = self.backend.process
        with patch("autodl_watcher.desktop_backend.CLOSE_BUDGET", 3):
            self.assertTrue(self.backend.close()["closed"])
        self.assertIsNotNone(worker.poll())

    def test_stuck_owned_monitor_escalates_and_timeout_is_not_reported_as_saved(self):
        worker = Mock()
        worker.poll.return_value = None
        self.backend.process, self.backend.job = worker, "monitor"
        with patch("autodl_watcher.desktop_backend.CLOSE_BUDGET", .24), \
             patch("autodl_watcher.desktop_backend.MONITOR_GRACE", .02), \
             patch("autodl_watcher.desktop_backend.TERMINATE_GRACE", .03):
            with self.assertRaisesRegex(TimeoutError, "平台任务"):
                self.backend.close()
        worker.terminate.assert_called_once()
        worker.kill.assert_called_once()
        self.assertFalse(self.backend.closed)
        self.assertTrue(self.backend.stop_file.exists())

    def test_startup_yaml_error_reports_location_but_omits_original_line(self):
        bad = self.root / "config.local.yaml"
        bad.write_text("telemetry: [https://fixture.invalid/?token=FIXTURE_PRIVATE_MARKER", encoding="utf-8")
        result = subprocess.run([sys.executable, "-s", "-u", "-m", "autodl_watcher.desktop_backend"],
            cwd=self.root, env=child_environment(self.root), input="", capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("FIXTURE_PRIVATE_MARKER", result.stdout + result.stderr)
        self.assertRegex(json.loads(result.stdout)["data"]["message"], r"config\.local\.yaml.*第 \d+ 行")

    def test_shutdown_releases_blocked_log_reads_after_accepted_changes(self):
        from autodl_watcher import desktop_backend as bridge
        import threading
        entered, released = threading.Event(), threading.Event()
        events = []
        backend = self.backend
        backend.save_server({"id": "s", "name": "测试", "ssh_alias": "fixture"})
        state = backend.training.states["s"]
        card = {"key": "boot:1:2", "pid": 1, "alive": True, "log_path": "/train.log", "log_identity": "1:42",
                "log_sources": [{"path": "/train.log", "identity": "1:42"}]}
        state["snapshot"] = {"cards": [card]}
        original_close = state["connection"].close

        def slow_read(_):
            entered.set()
            if not released.wait(4):
                raise TimeoutError("未收到停止信号")
            events.append("read-finished")
            raise OSError("测试连接已关闭")

        def close():
            events.append(("close", backend.preferences["user"]))
            original_close()
            released.set()

        def requests():
            yield json.dumps({"id": 1, "method": "training.log", "params": {"server_id": "s", "task_key": card["key"]}})
            self.assertTrue(entered.wait(2))
            yield json.dumps({"id": 2, "method": "preferences.save", "params": {"user": "before-close"}})
            yield json.dumps({"id": 3, "method": "shutdown"})

        output = io.StringIO()
        with patch.object(state["connection"], "read_log", side_effect=slow_read), \
                patch.object(state["connection"], "close", side_effect=close), \
                patch.object(bridge, "DesktopBackend", return_value=backend), patch.object(bridge, "check_environment"), \
                patch.object(bridge, "RPC_DRAIN_BUDGET", .6), patch.object(sys, "argv", ["bridge"]), \
                patch.object(sys, "stdin", requests()), patch.object(sys, "stdout", output):
            bridge.main()
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(replies[-1], {"id": 3, "result": {"closed": True}})
        self.assertEqual(events, [("close", "before-close"), "read-finished"])
        self.assertFalse(backend._full_log_reads)
        self.assertFalse(any(t.name.startswith("desktop-rpc") for t in threading.enumerate()))

    def test_jsonl_bridge_recovers_from_malformed_input_and_settles_prior_write(self):
        requests = ['{bad', json.dumps({"id": 1, "method": "preferences.save", "params": {"user": "saved-at-close"}}),
                    json.dumps({"id": 2, "method": "shutdown"})]
        result = subprocess.run([sys.executable, "-s", "-u", "-m", "autodl_watcher.desktop_backend"],
            cwd=self.root, env=child_environment(self.root), input="\n".join(requests) + "\n",
            capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(replies[0]["event"], "ready")
        self.assertTrue(any(reply.get("id") is None and reply.get("error") for reply in replies))
        self.assertEqual([reply["id"] for reply in replies if reply.get("result")], [1, 2])
        self.assertTrue(replies[-1]["result"]["closed"])
        self.assertEqual(read_settings(self.root / ".ui/preferences.yaml")["user"], "saved-at-close")

    def test_shutdown_waits_for_own_training_and_restores_observer(self):
        self.backend.save_server({"id": "demo", "name": "测试", "ssh_alias": "example"})
        result = self.backend.dispatch("shutdown")
        self.assertTrue(result["closed"])
        self.assertTrue(self.backend.closed)
        self.assertFalse(self.backend.training.busy())
        self.assertFalse(self.backend.stop_file.exists())

    def test_stopped_training_can_show_cached_original_log_without_live_ssh(self):
        self.backend.save_server({"id": "demo", "name": "测试", "ssh_alias": "example"})
        card = {"key": "boot:1:2", "pid": 1, "alive": False, "log_path": "/project/training.log",
                "details": "epoch=3 loss=0.02", "preview": "short preview"}
        self.backend.training.states["demo"].update(active=False, snapshot={"cards": [card], "error": "SSH已断开"})
        with patch.object(self.backend.training, "prepare_log_read") as prepare:
            result = self.backend.dispatch("training.log", {"server_id": "demo", "task_key": card["key"], "full": False})
        self.assertEqual(result["text"], card["details"])
        self.assertEqual(result["path"], card["log_path"])
        self.assertFalse(result["full"])
        self.assertIn("最近采样", result["note"])
        prepare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
