import queue
from dataclasses import replace
import threading
import time
import unittest
from unittest.mock import Mock, patch

from autodl_watcher.training_config import TrainingServer
from autodl_watcher.training_tracker import TrainingTracker
from autodl_watcher.training_service import TrainingService
from training_helpers import wait_training
from test_training import LOG, snapshot


class BackgroundTrainingTest(unittest.TestCase):
    def setUp(self):
        self.service = TrainingService(queue.Queue())
        self.server = TrainingServer("s", "offline", "offline")
        self.service.register(self.server)
        self.addCleanup(lambda: wait_training(self.service))

    def test_stop_does_not_wait_for_owned_connection_and_busy_tracks_cleanup(self):
        entered, release = threading.Event(), threading.Event()
        connection = self.service.states["s"]["connection"]
        def close():
            entered.set()
            release.wait(2)
            connection.closed = True
        with patch.object(connection, "close", side_effect=close):
            try:
                self.service.stop("s")
                self.assertTrue(entered.wait(1))
                self.assertFalse(release.is_set())
                self.assertTrue(self.service.busy())
                self.assertTrue(self.service.stopping("s"))
                with self.assertRaisesRegex(ValueError, "收尾"):
                    self.service.start("s", 60)
            finally:
                release.set()
                wait_training(self.service)
        self.assertFalse(self.service.busy())
        self.service.start("s", 60)
        self.assertFalse(self.service.states["s"]["connection"].closed)

    def test_raw_response_parses_off_caller_thread_and_notifies_on_receive_thread(self):
        main_thread = threading.get_ident()
        parsed_threads, applied_threads = [], []
        original = TrainingTracker.update
        def update(tracker, value, **kwargs):
            parsed_threads.append(threading.get_ident())
            return original(tracker, value, **kwargs)
        self.service.on_snapshot = lambda server_id, value: applied_threads.append(threading.get_ident())
        with patch.object(TrainingTracker, "update", update):
            self.service.receive(("s", 0, snapshot(), ""))
            wait_training(self.service)
        self.assertTrue(parsed_threads)
        self.assertNotIn(main_thread, parsed_threads)
        self.assertEqual(applied_threads, [main_thread])
        self.assertEqual(self.service.snapshot("s")["cards"][0]["progress"]["step"], 2696)

    def test_second_stop_during_close_does_not_orphan_completion_or_block_removal(self):
        self.service.start("s", 60)
        connection = self.service.states["s"]["connection"]
        entered, release = threading.Event(), threading.Event()

        def close():
            entered.set()
            release.wait(2)

        with patch.object(connection, "close", side_effect=close) as closing:
            self.service.stop("s")
            try:
                self.assertTrue(entered.wait(1))
                self.service.stop("s")
            finally:
                release.set()
                wait_training(self.service)
            closing.assert_called_once()
        self.service.require_idle("s")

    def test_manual_health_uses_a_temporary_connection_and_keeps_last_failure_after_recovery(self):
        invalid = {"internet": {"status": "failed", "target": "https://github.com/", "detail": "TLS 验证失败"}}
        recovered = {"internet": {"status": "ok", "target": "https://github.com/", "detail": "HTTP 200"}}
        dedicated = Mock(server=self.server)
        dedicated.check_health.side_effect = [invalid, recovered, OSError("SSH 无法认证")]
        with patch("autodl_watcher.training_service.TrainingConnection", return_value=dedicated):
            for expected in (invalid, recovered, {}):
                self.service.check_health("s")
                wait_training(self.service)
                self.assertEqual(self.service.health("s")["last"]["checks"], expected)
                self.assertFalse(self.service.status("s")["active"])
                self.assertEqual(self.service.status("s")["samples"], 0)
                self.assertIsNone(self.service.snapshot("s"))
                if expected is recovered:
                    self.assertEqual(self.service.health("s")["failure"]["checks"], invalid)
        self.assertEqual(self.service.health("s")["failure"]["error"], "SSH 无法认证")
        self.assertEqual(dedicated.close.call_count, 3)
        dedicated.collect.assert_not_called()

    def test_automatic_health_is_available_before_training_reads_finish_and_is_rate_limited(self):
        self.service.check_server_health = True
        self.service.start("s", 1)
        connection = self.service.states["s"]["connection"]
        entered, release = threading.Event(), threading.Event()
        checks = {"internet": {"status": "failed", "target": "https://github.com/", "detail": "超时"}}

        def sample(previous):
            entered.set()
            release.wait(2)
            return snapshot()

        with patch.object(connection, "check_health", return_value=checks) as check, \
             patch.object(connection, "collect", side_effect=sample) as collect, \
             patch("autodl_watcher.training_service.time.monotonic", return_value=100) as now:
            self.service.tick()
            try:
                self.assertTrue(entered.wait(1))
                kind, value = self.service.events.get(timeout=1)
                self.assertEqual(kind, "training")
                self.service.receive(value)
                self.assertEqual(self.service.health("s")["last"]["checks"], checks)
                self.assertTrue(self.service.status("s")["busy"])
                with self.assertRaisesRegex(ValueError, "稍后"):
                    self.service.check_health("s")
            finally:
                release.set()
                wait_training(self.service)
            now.return_value = 102
            self.service.tick()
            wait_training(self.service)
        check.assert_called_once()
        self.assertEqual(collect.call_count, 2)

    def test_failed_automatic_health_does_not_dial_the_same_host_again_in_that_cycle(self):
        self.service.check_server_health = True
        self.service.start("s", 1)
        connection = self.service.states["s"]["connection"]
        with patch.object(connection, "check_health", side_effect=OSError("SSH 连接中断")) as check, \
             patch.object(connection, "collect") as collect:
            self.service.tick()
            wait_training(self.service)
        check.assert_called_once()
        collect.assert_not_called()
        self.assertEqual(self.service.status("s")["failures"], 1)
        self.assertEqual(self.service.health("s")["last"]["checks"], {})
        self.assertEqual(self.service.health("s")["failure"]["error"], "SSH 连接中断")

    def test_stopping_closes_the_temporary_connection_and_ignores_its_late_result(self):
        entered, closed = threading.Event(), threading.Event()
        connection = Mock(server=self.server)

        def check(url, proxy):
            entered.set()
            closed.wait(2)
            return {"internet": {"status": "failed", "target": url, "detail": "超时"}}

        connection.check_health.side_effect = check
        connection.close.side_effect = closed.set
        with patch("autodl_watcher.training_service.TrainingConnection", return_value=connection):
            self.service.check_health("s")
            self.assertTrue(entered.wait(1))
            self.service.stop("s")
            self.assertTrue(closed.wait(1))
            wait_training(self.service)
        self.assertIsNone(self.service.health("s")["last"])
        self.assertIsNone(self.service.health("s")["failure"])
        self.assertFalse(self.service.health("s")["checking"])

    def test_changing_only_the_url_during_a_check_preserves_the_connection_and_failure_target(self):
        self.service.start("s", 60)
        connection = self.service.states["s"]["connection"]
        old = self.server.internet_url
        new = "https://pypi.org/"
        entered, release = threading.Event(), threading.Event()
        def check(url, proxy):
            if url == old:
                entered.set()
                release.wait(2)
                return {"internet": {"target": url, "status": "failed", "detail": "TLS 握手超时"}}
            return {"internet": {"target": url, "status": "ok", "detail": "HTTP 200"}}
        with patch.object(connection, "check_health", side_effect=check) as probe:
            self.service.check_health("s")
            try:
                self.assertTrue(entered.wait(1))
                self.service.register(replace(self.server, internet_url=new))
                self.assertEqual(self.service.health("s")["internet_url"], old)
            finally:
                release.set()
                wait_training(self.service)
            self.assertEqual(self.service.health("s")["internet_url"], new)
            self.service.check_health("s")
            wait_training(self.service)
            self.assertEqual([call.args[0] for call in probe.call_args_list], [old, new])
        self.assertIs(self.service.states["s"]["connection"], connection)
        self.assertEqual(self.service.health("s")["failure"]["internet_url"], old)
        self.assertEqual(self.service.health("s")["last"]["internet_url"], new)

    def test_changing_proxy_only_keeps_the_inflight_route_and_previous_failure(self):
        self.service.start("s", 60)
        connection = self.service.states["s"]["connection"]
        old_proxy, new_proxy = "", "http://127.0.0.1:7890"
        entered, release = threading.Event(), threading.Event()
        def check(target, proxy):
            if proxy == old_proxy:
                entered.set()
                release.wait(2)
                return {"internet": {"target": target, "status": "failed", "detail": "TLS 握手超时"}}
            return {"internet": {"target": target, "status": "ok", "detail": "HTTP 200"},
                    "proxy": {"target": proxy, "status": "ok", "detail": "HTTP CONNECT 200", "evidence": "tunnel"}}
        with patch.object(connection, "check_health", side_effect=check) as probe:
            self.service.check_health("s")
            try:
                self.assertTrue(entered.wait(1))
                self.service.register(replace(self.server, internet_proxy=new_proxy))
                self.assertEqual(self.service.health("s")["internet_proxy"], old_proxy)
            finally:
                release.set()
                wait_training(self.service)
            self.assertEqual(self.service.health("s")["internet_proxy"], new_proxy)
            self.service.check_health("s")
            wait_training(self.service)
        self.assertEqual([call.args[1] for call in probe.call_args_list], [old_proxy, new_proxy])
        self.assertIs(self.service.states["s"]["connection"], connection)
        self.assertEqual(self.service.health("s")["failure"]["internet_proxy"], old_proxy)
        self.assertEqual(self.service.health("s")["last"]["internet_proxy"], new_proxy)

    def test_stop_during_parse_discards_tracker_changes_and_old_error(self):
        state = self.service.states["s"]
        state["snapshot"] = state["tracker"].update(snapshot())
        prior_tracker, prior_snapshot = state["tracker"], state["snapshot"]
        entered, release = threading.Event(), threading.Event()
        original = TrainingTracker.update
        def update(tracker, value, **kwargs):
            entered.set()
            release.wait(2)
            return original(tracker, value, **kwargs)
        with patch.object(TrainingTracker, "update", update):
            self.service.receive(("s", 0, snapshot(LOG + "RuntimeError: old failure"), ""))
            try:
                self.assertTrue(entered.wait(1))
                self.service.stop("s")
                self.assertTrue(self.service.busy())
            finally:
                release.set()
                wait_training(self.service)
        self.assertIs(state["tracker"], prior_tracker)
        self.assertIs(state["snapshot"], prior_snapshot)
        self.assertFalse(state["snapshot"]["cards"][0]["progress"]["error"])

    def test_reparse_coalesces_during_sample_and_never_collects_again(self):
        state = self.service.states["s"]
        state["snapshot"] = state["tracker"].update(snapshot())
        self.service.start("s", 60)
        connection = state["connection"]
        entered, release = threading.Event(), threading.Event()
        def collect(previous):
            entered.set()
            release.wait(2)
            return snapshot(LOG.replace("2696", "3000"))
        with patch.object(connection, "collect", side_effect=collect) as sample:
            self.service.tick()
            try:
                self.assertTrue(entered.wait(1))
                for _ in range(10):
                    self.service.reparse("s")
                    self.service.tick()
            finally:
                release.set()
                wait_training(self.service)
            sample.assert_called_once()
        self.assertEqual(state["snapshot"]["cards"][0]["progress"]["step"], 3000)
        self.assertFalse(state["busy"])
        self.assertGreater(state["due"], time.monotonic())

    def test_rule_reparse_requested_while_ssh_closes_runs_after_cleanup(self):
        state = self.service.states["s"]
        state["snapshot"] = state["tracker"].update(snapshot())
        original_stamp = state["snapshot"]["received_at"]
        entered, release = threading.Event(), threading.Event()
        connection = state["connection"]
        def close():
            entered.set()
            release.wait(2)
        with patch.object(connection, "close", side_effect=close), patch.object(connection, "collect") as collect:
            self.service.stop("s")
            try:
                self.assertTrue(entered.wait(1))
                self.service.reparse("s")
                self.assertTrue(state["reparse_pending"])
            finally:
                release.set()
                wait_training(self.service)
            collect.assert_not_called()
        self.assertFalse(state["reparse_pending"])
        self.assertEqual(state["snapshot"]["received_at"], original_stamp)
        self.assertEqual(state["snapshot"]["cards"][0]["progress"]["step"], 2696)

    def test_history_trims_only_old_raw_text_and_preserves_error_facts(self):
        tracker = TrainingTracker(self.server)
        for index in range(40):
            value = snapshot(LOG + "RuntimeError: failure-" + str(index), False)
            value["tasks"][0].update(key=f"boot:{index}:100", pid=index)
            tracker.update(value)
        self.assertEqual(len(tracker.references), 32)
        self.assertEqual(len(tracker.previous()), 32)
        self.assertEqual(len(tracker.known), 40)
        old = tracker.known["boot:0:100"]
        self.assertFalse(old["details"])
        self.assertIn("最近32条", old["details_note"])
        self.assertIn("failure-0", old["progress"]["error"])
        self.assertEqual(old["level"], "error")
        self.assertTrue(tracker.known["boot:39:100"]["details"])
        partial = tracker.update(dict(snapshot(), tasks=[], scan_ok=False))
        self.assertEqual(len(partial["cards"]), 40)
        self.assertTrue(all(card["level"] == "error" for card in partial["cards"]))

    def test_dead_log_uses_verified_file_handle_without_reading_until_changed(self):
        import os
        import tempfile
        from pathlib import Path
        from autodl_watcher import remote_probe
        from autodl_watcher.training_events import parse_progress
        tracker = TrainingTracker(self.server)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "train.log"
            data = LOG + "\nRuntimeError: out of memory\n"
            path.write_bytes(data.encode())
            with patch.object(os, "getuid", return_value=path.stat().st_uid, create=True), \
                    patch.object(os, "O_NONBLOCK", getattr(os, "O_NONBLOCK", 0), create=True):
                sample = snapshot()
                sample["tasks"][0]["logs"] = [remote_probe.read_log(path)]
                tracker.update(sample)
                with patch.object(os, "fdopen", wraps=os.fdopen) as raw_stream:
                    first = remote_probe.history_task(tracker.previous()[0], set())
                    raw_stream.assert_called_once()  # 首次退出读取最后的同一份日志。
                    raw_stream.reset_mock()
                    tracker.update(dict(sample, tasks=[first]))
                    wire = remote_probe.history_task(tracker.previous()[0], set())
                    self.assertTrue(wire["unchanged"])
                    self.assertNotIn("logs", wire)
                    raw_stream.assert_not_called()
                    with patch("autodl_watcher.training_tracker.parse_progress", side_effect=AssertionError("重复解析")):
                        cached = tracker.update(dict(sample, tasks=[wire]))
                    self.assertEqual(cached["cards"][0]["level"], "error")
                    with patch("autodl_watcher.training_tracker.parse_progress", wraps=parse_progress) as parse:
                        reparsed = TrainingService._parsed(tracker, cached, reparse=True)
                    self.assertTrue(parse.called)
                    self.assertIn("out of memory", reparsed.snapshot["cards"][0]["progress"]["error"])
                    path.write_bytes((data + "later\n").encode())
                    changed = remote_probe.history_task(tracker.previous()[0], set())
                    self.assertNotIn("unchanged", changed)
                    raw_stream.assert_called_once()
                    cached["cards"][0]["progress"]["error"] = "display mutation"
                    self.assertIn("out of memory", tracker.known[first["key"]]["progress"]["error"])

    def test_reparse_does_not_restore_evicted_raw_logs_from_the_last_snapshot(self):
        tracker = TrainingTracker(self.server)
        sample = snapshot(LOG + "\nRuntimeError: saved OOM", alive=False)
        sample["tasks"] = [dict(sample["tasks"][0], key=f"run-{i}") for i in range(34)]
        result = tracker.update(sample)
        self.assertEqual(sum(bool(task["logs"]) for task in result["tasks"]), 32)
        reparsed = TrainingService._parsed(tracker, result, reparse=True)
        self.assertEqual(set(reparsed.tracker.references), {f"run-{i}" for i in range(2, 34)})
        self.assertEqual(reparsed.tracker.known["run-0"]["details"], "")
        self.assertIn("saved OOM", reparsed.tracker.known["run-0"]["progress"]["error"])

    def test_rotated_and_denied_history_keeps_original_identity_and_error_without_new_bytes(self):
        import os
        import tempfile
        from pathlib import Path
        from autodl_watcher import remote_probe
        tracker = TrainingTracker(self.server)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "train.log"
            path.write_bytes((LOG + "\nRuntimeError: original OOM\n").encode())
            with patch.object(os, "getuid", return_value=path.stat().st_uid, create=True), \
                    patch.object(os, "O_NONBLOCK", getattr(os, "O_NONBLOCK", 0), create=True):
                sample = snapshot()
                log = remote_probe.read_log(path)
                sample["tasks"][0]["logs"] = [log]
                tracker.update(sample)
                archived = path.with_suffix(".old")
                path.rename(archived)
                path.write_text("NEW TASK PRIVATE LOG", encoding="utf-8")
                for failure in ("轮转", "读取权限"):
                    if failure == "读取权限":
                        path.unlink()
                        archived.rename(path)  # inode、大小、时间都恢复，只在打开时拒绝读取。
                    original_open = os.open
                    def checked_open(filename, flags):
                        self.assertEqual(flags, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOCTTY", 0))
                        if failure == "读取权限":
                            raise PermissionError("denied")
                        return original_open(filename, flags)
                    with patch.object(os, "open", side_effect=checked_open) as opened, \
                            patch.object(os, "fdopen", side_effect=AssertionError("不可读的新内容")):
                        wire = remote_probe.history_task(tracker.previous()[0], set())
                    opened.assert_called_once()
                    self.assertNotIn("unchanged", wire)
                    self.assertIn(failure, wire["logs"][0]["error"])
                    self.assertNotIn("head", wire["logs"][0])
                    view = tracker.update(dict(sample, tasks=[wire]))
                    card = view["cards"][0]
                    self.assertFalse(card["alive"])
                    self.assertIn("original OOM", card["progress"]["error"])
                    self.assertEqual(card["log_identity"], log["identity"])
                    self.assertIn(failure, card["status"])
                    self.assertIn(failure, card["details_note"])
                    self.assertNotIn("NEW TASK PRIVATE LOG", card["details"])
                    self.assertEqual(tracker.previous()[0]["log_signatures"][0][0], log["identity"])
                    reparsed = TrainingService._parsed(tracker, view, reparse=True).snapshot["cards"][0]
                    self.assertIn(failure, reparsed["details_note"])
                wire = remote_probe.history_task(tracker.previous()[0], set())
                self.assertTrue(wire["unchanged"])
                recovered = tracker.update(dict(sample, tasks=[wire]))["cards"][0]
                self.assertNotIn("details_note", recovered)
                self.assertIn("original OOM", recovered["progress"]["error"])

    def test_history_fifo_is_opened_nonblocking_and_closed_without_a_content_stream(self):
        import os
        import stat
        from types import SimpleNamespace
        from autodl_watcher import remote_probe
        reference = {"key": "old:3:1", "was_alive": False, "log_paths": ["/fixture/pipe"],
                     "log_signatures": [["1:2", 8, 10]]}
        with patch.object(os, "O_NONBLOCK", 2048, create=True), patch.object(os, "open", return_value=37) as opened, \
                patch.object(os, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFIFO)), \
                patch.object(os, "fdopen", side_effect=AssertionError("FIFO must not be read")), patch.object(os, "close") as close:
            wire = remote_probe.history_task(reference, set())
        opened.assert_called_once_with("/fixture/pipe", os.O_RDONLY | 2048 | getattr(os, "O_NOCTTY", 0))
        close.assert_called_once_with(37)
        self.assertIn("普通文件", wire["logs"][0]["error"])
        self.assertNotIn("head", wire["logs"][0])

    def test_partial_scan_reparses_missing_dead_log_before_next_unchanged_reply(self):
        from test_training_rules import LINE, PROFILE
        rule = {}
        tracker = TrainingTracker(self.server, lambda task: rule or None)
        sample = snapshot(LINE + "\nRuntimeError: original failure", alive=False)
        task = sample["tasks"][0]
        task["logs"][0].update(identity="dev:inode", modified_ns=1)
        initial = tracker.update(sample)
        self.assertEqual(initial["cards"][0]["rule_status"], "默认监控")
        partial = tracker.update(dict(sample, tasks=[], scan_ok=False))
        rule.update(profile=PROFILE, log_path=task["logs"][0]["path"])
        revised = TrainingService._parsed(tracker, partial, reparse=True)
        self.assertEqual(revised.snapshot["tasks"], [])
        self.assertFalse(revised.snapshot["scan_ok"])
        self.assertIn("solver专用", revised.snapshot["cards"][0]["rule_status"])
        wire = dict(task, unchanged=True)
        del wire["logs"]
        final = revised.tracker.update(dict(sample, tasks=[wire]))["cards"][0]
        self.assertIn("solver专用", final["rule_status"])
        self.assertEqual(final["progress"]["step"], 40)
        self.assertIn("original failure", final["progress"]["error"])

    def test_fork_preserves_failure_when_log_rolls_without_sharing_mutable_history(self):
        tracker = TrainingTracker(self.server)
        tracker.update(snapshot(LOG + "RuntimeError: CUDA out of memory"))
        copied = tracker.fork()
        value = snapshot();value["tasks"][0]["logs"] = []
        card = copied.update(value)["cards"][0]
        self.assertEqual(card["level"], "error")
        card["progress"]["error"] = "changed only in fork"
        self.assertIn("out of memory", tracker.known[card["key"]]["progress"]["error"])


if __name__ == "__main__":
    unittest.main()
