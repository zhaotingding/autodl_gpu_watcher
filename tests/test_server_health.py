from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from autodl_watcher import remote_probe
from autodl_watcher.training_config import TrainingServer, load_servers, save_servers


@contextmanager
def http_proxy_fixture(handler):
    with HTTPServer(("127.0.0.1", 0), handler) as proxy:
        thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{proxy.server_port}"
        finally:
            proxy.shutdown()
            thread.join()


class RemoteHealthTest(unittest.TestCase):
    def test_per_server_urls_round_trip_and_old_configuration_keeps_its_default(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "servers.yaml"
            path.write_text("- id: old\n  name: Old\n  ssh_alias: old\n  custom: keep\n", encoding="utf-8")
            old, = load_servers(path)
            self.assertEqual(old.internet_url, "https://github.com/")
            self.assertEqual(old.internet_proxy, "")
            other = TrainingServer("other", "Other", "other", internet_url="https://pypi.org/",
                                   internet_proxy="http://127.0.0.1:7890")
            save_servers(path, [old, other])
            self.assertEqual(load_servers(path), [old, other])
            self.assertIn("custom: keep", path.read_text(encoding="utf-8"))
        for invalid in ("", "example.org", "file:///x", "https://", "http://a:bad/", "https://a:99999/",
                        "https://u:p@a/", "https://a/#fragment", "https://a/\nb"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "探测网址"):
                TrainingServer("s", "S", "alias", internet_url=invalid).validate()

        for proxy in ("socks5h://localhost:7890", "https://localhost:7890", "http://u:p@localhost:7890",
                      "http://localhost:7890/query", "http://localhost:7890/?token=private", "http://x:99999"):
            with self.subTest(proxy=proxy), self.assertRaisesRegex(ValueError, "HTTP 代理") as error:
                TrainingServer("s", "S", "alias", internet_proxy=proxy).validate()
            self.assertNotIn("private", str(error.exception))

    def test_invalid_idna_is_rejected_before_dns_and_in_older_probe_requests(self):
        worker = {"__name__": "test_worker"}
        exec(remote_probe._HEALTH_WORKER, worker)
        for host in ("x" * 64 + ".example", "bad..example"):
            url = "https://" + host + "/"
            with self.subTest(host=host):
                with self.assertRaisesRegex(ValueError, "探测网址"):
                    TrainingServer("s", "S", "alias", internet_url=url).validate()
                with self.assertRaisesRegex(ValueError, "代理"):
                    TrainingServer("s", "S", "alias", internet_proxy="http://" + host).validate()
                with patch.object(socket, "getaddrinfo") as dns, redirect_stdout(io.StringIO()):
                    status, reason = worker["internet"](url, 5)
                    self.assertEqual(status, "failed")
                    self.assertIn("域名", reason)
                    dns.assert_not_called()
        TrainingServer("s", "S", "alias", internet_url="https://样例.example/").validate()
        TrainingServer("s", "S", "alias", internet_url="https://[::1]/").validate()

    def test_timeout_after_connect_marks_only_the_target_as_failed(self):
        child = Mock()
        via = "http://127.0.0.1:7890"
        progress = '\n'.join(map(json.dumps, [
            {"proxy": {"status": "ok", "evidence": "tunnel", "detail": "HTTP CONNECT 200"}},
            "TLS 握手"
        ])).encode("ascii")
        child.communicate.side_effect = subprocess.TimeoutExpired("probe", 5, output=progress)
        with patch.object(remote_probe.subprocess, "Popen", return_value=child) as launch:
            checks = remote_probe.collect({"operation": "check_health", "internet_url": "https://fixture.invalid/",
                                           "internet_proxy": via})["checks"]
        launch.assert_called_once()
        self.assertEqual((checks["proxy"]["target"], checks["proxy"]["status"]), (via, "ok"))
        self.assertEqual(checks["internet"]["status"], "failed")
        self.assertIn("TLS 握手", checks["internet"]["detail"])

        partial = ('\n'.join(map(json.dumps, [
            {"proxy": {"status": "ok", "evidence": "tcp", "detail": "已连接代理端口"}},
            "HTTP 代理 CONNECT"
        ])) + '\n').encode("ascii")
        child.communicate.side_effect = subprocess.TimeoutExpired("probe", 5, output=partial)
        with patch.object(remote_probe.subprocess, "Popen", return_value=child):
            checks = remote_probe.check_health("", "https://fixture.invalid/", via)["checks"]
        self.assertEqual(checks["proxy"]["evidence"], "tcp")
        self.assertEqual(checks["internet"]["status"], "unmeasured")
        self.assertIn("CONNECT", checks["internet"]["detail"])

    def test_proxy_rejection_and_target_tls_failure_are_distinct_using_one_connect(self):
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def do_CONNECT(self):
                seen.append(self.path)
                self.send_response(407 if self.path.startswith("restricted.") else 200)
                self.end_headers()
                self.close_connection = True
            def log_message(self, *_):
                pass
        with http_proxy_fixture(Handler) as proxy:
            for host, expected in (("restricted.invalid", ("failed", "unmeasured")), ("other.invalid", ("ok", "failed"))):
                target = "https://" + host + ":8443/x"
                checks = remote_probe.collect({"operation": "check_health", "internet_url": target, "internet_proxy": proxy})["checks"]
                self.assertEqual((checks["proxy"]["status"], checks["internet"]["status"]), expected)
                self.assertEqual((checks["proxy"]["target"], checks["internet"]["target"]), (proxy, target))
                if expected[0] == "ok":
                    self.assertEqual(checks["proxy"]["evidence"], "tunnel")
                    self.assertIn("TLS", checks["internet"]["detail"])
                else:
                    self.assertIn("407", checks["proxy"]["detail"])
        self.assertEqual(seen, ["restricted.invalid:8443", "other.invalid:8443"])

    def test_http_forwarding_uses_the_absolute_target_and_handles_proxy_auth(self):
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                seen.append((self.path, self.headers["Host"]))
                self.send_response(407 if self.path.endswith("/auth") else 503 if self.path.endswith("/down") else 204)
                self.end_headers()
            def log_message(self, *_):
                pass
        with http_proxy_fixture(Handler) as proxy:
            for suffix, expected in (("check?run=1", ("ok", "ok")), ("down", ("ok", "failed")), ("auth", ("failed", "unmeasured"))):
                target = "http://no-dns.invalid:8081/" + suffix
                checks = remote_probe.collect({"operation": "check_health", "internet_url": target, "internet_proxy": proxy})["checks"]
                self.assertEqual((checks["proxy"]["status"], checks["internet"]["status"]), expected)
                self.assertEqual(seen[-1], (target, "no-dns.invalid:8081"))
        self.assertEqual(len(seen), 3)

    @unittest.skipUnless(shutil.which("openssl"), "真实 TLS 回环验收使用 OpenSSL 生成临时测试证书")
    def test_real_tls_after_connect_checks_target_certificate_and_sends_one_head(self):
        seen = []
        with tempfile.TemporaryDirectory() as directory:
            crt, key = (Path(directory)/name for name in ("fixture.crt", "fixture.key"))
            config = Path(directory) / "openssl.cnf"
            config.write_text("[req]\nprompt=no\ndistinguished_name=subject\nx509_extensions=extensions\n"
                              "[subject]\nCN=health-fixture.invalid\n[extensions]\nsubjectAltName=DNS:health-fixture.invalid\n"
                              "basicConstraints=critical,CA:TRUE\n", encoding="ascii")
            subprocess.run([shutil.which("openssl"), "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                            "-config", str(config),
                            "-keyout", str(key), "-out", str(crt)], capture_output=True, check=True, timeout=20)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(crt, key)
            class Handler(BaseHTTPRequestHandler):
                def do_CONNECT(self):
                    seen.append(("CONNECT", self.path))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.flush()
                    self.close_connection = True
                    # 本机代理在隧道内充当合成目标站点，校验目标域名和真实 TLS 握手。
                    try:
                        sock = tls.wrap_socket(self.connection, server_side=True)
                    except (ssl.SSLError, ConnectionResetError):
                        # 客户端在域名校验失败后可以直接重置测试连接。
                        return
                    with sock, sock.makefile("rb") as request:
                        seen.append(tuple(request.readline().decode("ascii").split()[:2]))
                        while request.readline() not in (b"\r\n", b""):
                            pass
                        sock.sendall(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                def log_message(self, *_):
                    pass
            with http_proxy_fixture(Handler) as proxy, patch.dict(os.environ, SSL_CERT_FILE=str(crt)):
                for host, status in (("health-fixture.invalid", "ok"), ("wrong-fixture.invalid", "failed")):
                    checks = remote_probe.collect({"operation": "check_health", "internet_url": f"https://{host}/ok?a=1",
                                                   "internet_proxy": proxy})["checks"]
                    self.assertEqual(checks["proxy"]["evidence"], "tunnel")
                    self.assertEqual(checks["internet"]["status"], status)
                    self.assertIn("204" if status == "ok" else "证书验证失败", checks["internet"]["detail"])
        self.assertEqual(seen, [("CONNECT", "health-fixture.invalid:443"), ("HEAD", "/ok?a=1"), ("CONNECT", "wrong-fixture.invalid:443")])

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
