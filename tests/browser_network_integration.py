"""显式运行 Windows Edge 本地回环、请求过滤与浏览器缓存验收。"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import threading
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from autodl_watcher.collectors.platform import PlatformBrowserCollector
from autodl_watcher.login import find_edge_executable
import test_collectors


class BrowserNetworkIntegration(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "真实浏览器验收使用Windows Edge")
    def test_local_browser_blocks_analytics_keeps_api_and_http_cache(self):
        edge = find_edge_executable()
        if not edge:
            self.skipTest("未安装Edge；仍执行模拟生命周期测试")
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                requests.append(self.path)
                if self.path == "/":
                    body = b'<link rel="stylesheet" href="/style.css"><script>fetch("/api").then(r=>r.text()).then(t=>window.result=t);fetch("/analytics").catch(()=>window.blocked=true);</script>'
                    content = "text/html"
                elif self.path == "/style.css":
                    body, content = b"body{background:rgb(12,34,56)}", "text/css"
                else:
                    body, content = b"ok", "text/plain"
                self.send_response(200)
                self.send_header("Content-Type", content)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "max-age=3600" if self.path == "/style.css" else "no-store")
                self.end_headers()
                self.wfile.write(body)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        address = f"http://127.0.0.1:{server.server_port}"
        collector = PlatformBrowserCollector(test_collectors.PlatformClassificationV052Test._config())
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=str(edge), headless=True,
                    args=["--no-proxy-server", "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost"])
                try:
                    context = browser.new_context()
                    collector._context = context
                    with patch("autodl_watcher.collectors.platform._MONITOR_BLOCKED_URLS", (address + "/analytics*",)):
                        for _ in range(2):
                            page = context.new_page()
                            collector._filter_monitor_page(page)
                            page.goto(address)
                            page.wait_for_function("window.result === 'ok' && window.blocked === true")
                            self.assertEqual(page.evaluate("getComputedStyle(document.body).backgroundColor"), "rgb(12, 34, 56)")
                            page.close()
                            self.assertEqual(collector._page_filters, {})
                    self.assertEqual(requests.count("/api"), 2)
                    self.assertEqual(requests.count("/analytics"), 0)
                    self.assertEqual(requests.count("/style.css"), 1)  # 新页面复用缓存，没有因拦截而重复下载。
                finally:
                    browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
