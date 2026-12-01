from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from autodl_watcher import remote_probe
from autodl_watcher.training_config import TrainingServer, load_servers, save_servers


class RemoteHealthTest(unittest.TestCase):
    def test_per_server_urls_round_trip_and_old_configuration_keeps_its_default(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "servers.yaml"
            path.write_text("- id: old\n  name: Old\n  ssh_alias: old\n  custom: keep\n", encoding="utf-8")
            old, = load_servers(path)
            self.assertEqual(old.internet_url, "https://github.com/")
            other = TrainingServer("other", "Other", "other", internet_url="https://pypi.org/")
            save_servers(path, [old, other])
            self.assertEqual(load_servers(path), [old, other])
            self.assertIn("custom: keep", path.read_text(encoding="utf-8"))
        for invalid in ("", "example.org", "file:///x", "https://", "http://a:bad/", "https://a:99999/",
                        "https://u:p@a/", "https://a/#fragment", "https://a/\nb"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "探测网址"):
                TrainingServer("s", "S", "alias", internet_url=invalid).validate()

    def test_remote_worker_probes_the_selected_port_path_and_query_using_head(self):
        received = []
        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                received.append(self.path)
                self.send_response(503 if self.path.startswith("/busy") else 204)
                self.end_headers()
            def log_message(self, *_):
                pass
        with HTTPServer(("127.0.0.1", 0), Handler) as fixture:
            thread = threading.Thread(target=fixture.serve_forever, daemon=True)
            thread.start()
            try:
                for path, status, code in (("/ready?sample=1", "ok", "204"), ("/busy", "failed", "503")):
                    target = f"http://127.0.0.1:{fixture.server_port}{path}"
                    result = remote_probe.collect({"operation": "check_health", "internet_url": target})["checks"]["internet"]
                    self.assertEqual((result["target"], result["status"]), (target, status))
                    self.assertIn(code, result["detail"])
            finally:
                fixture.shutdown()
                thread.join()
        self.assertEqual(received, ["/ready?sample=1", "/busy"])

    def test_hard_deadline_reports_the_last_stage_of_the_actual_request(self):
        child = Mock()
        progress = (json.dumps("TCP 连接") + "\n" + json.dumps("TLS 握手") + "\n").encode("ascii")
        child.communicate.side_effect = subprocess.TimeoutExpired("probe", 5, output=progress)
        target = "https://example.test:444/status"
        with patch.object(remote_probe.subprocess, "Popen", return_value=child):
            result = remote_probe.collect({"operation": "check_health", "internet_url": target})["checks"]["internet"]
        self.assertEqual((result["target"], result["status"]), (target, "failed"))
        self.assertIn("TLS 握手", result["detail"])
        self.assertIn("5 秒", result["detail"])

    def test_network_errors_distinguish_dns_refusal_certificate_and_early_tls_close(self):
        worker = {"__name__": "test_worker"}
        exec(remote_probe._HEALTH_WORKER, worker)
        target = "https://fixture.invalid/"
        def outcome():
            status, detail = worker["internet"](target, 5)
            self.assertEqual(status, "failed")
            return detail
        context = Mock()
        bad_cert = ssl.SSLCertVerificationError(1, "self-signed")
        bad_cert.verify_message = "self-signed certificate"
        context.wrap_socket.side_effect = [bad_cert, ssl.SSLEOFError("EOF")]
        with redirect_stdout(io.StringIO()), patch.object(ssl, "create_default_context", return_value=context):
            with patch.object(socket, "getaddrinfo", side_effect=socket.gaierror("no address")):
                self.assertIn("DNS 解析失败", outcome())
            with patch.object(socket, "getaddrinfo", return_value=[]), \
                    patch.dict(worker, connect_address=Mock(side_effect=[ConnectionRefusedError("refused"), Mock(), Mock()])):
                self.assertIn("TCP 连接失败", outcome())
                self.assertIn("TLS 证书验证失败：self-signed certificate", outcome())
                self.assertIn("TLS 握手期间连接提前关闭", outcome())

    def test_shared_deadline_returns_internet_result_when_nas_blocks(self):
        internet, nas = Mock(), Mock()
        internet.communicate.return_value = (json.dumps({"status": "ok", "detail": "HTTPS HEAD 返回 HTTP 200"}), None)
        nas.communicate.side_effect = subprocess.TimeoutExpired("NAS", 5)
        with patch.object(remote_probe.subprocess, "Popen", side_effect=[internet, nas]) as launch:
            result = remote_probe.collect({"operation": "check_health", "nas_path": "/mnt/nas"})
        self.assertEqual(result["checks"]["internet"]["status"], "ok")
        self.assertEqual(result["checks"]["nas"]["status"], "failed")
        self.assertIn("5 秒", result["checks"]["nas"]["detail"])
        self.assertEqual(launch.call_count, 2)
        nas.kill.assert_called_once()
        nas.stdout.close.assert_called_once()
        nas.wait.assert_not_called()

    def test_unconfigured_nas_starts_only_the_public_https_check(self):
        internet = Mock()
        internet.communicate.return_value = ('{"status":"failed","detail":"目标域名解析失败"}', None)
        with patch.object(remote_probe.subprocess, "Popen", return_value=internet) as launch:
            result = remote_probe.collect({"operation": "check_health"})
        self.assertEqual(set(result["checks"]), {"internet"})
        self.assertEqual(result["checks"]["internet"]["target"], "https://github.com/")
        self.assertEqual(result["checks"]["internet"]["status"], "failed")
        launch.assert_called_once()

    def test_actual_mount_id_wins_over_same_named_local_or_automount_entries(self):
        functions = {"__name__": "test_worker"}
        exec(remote_probe._HEALTH_WORKER, functions)
        mountinfo = [
            "21 1 0:19 / /home rw - ext4 /dev/test rw",
            "22 21 0:20 / /home/disk rw - autofs directory rw",
            "23 22 0:21 / /home/disk rw - cifs //fixture/share rw",
        ]
        self.assertEqual(functions["mount_type"]("23", mountinfo), "cifs")
        self.assertEqual(functions["mount_type"]("22", mountinfo), "autofs")
        self.assertEqual(functions["mount_type"]("21", mountinfo), "ext4")

    def test_server_accepts_only_optional_absolute_nas_directory(self):
        self.assertEqual(TrainingServer("test", "测试", "example").validate().nas_path, "")
        self.assertEqual(TrainingServer("test", "测试", "example", nas_path="/mnt/共享 盘").validate().nas_path, "/mnt/共享 盘")
        for path in ("共享/文件", r"D:\NAS", "/mnt/\ninvalid"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "NAS"):
                TrainingServer("test", "测试", "example", nas_path=path).validate()
