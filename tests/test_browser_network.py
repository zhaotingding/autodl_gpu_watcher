"""离线验证监控浏览器过滤与请求复用。真实 Edge 回环用例由 browser_network_integration.py 执行。"""
from contextlib import redirect_stdout
import io
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import Error
from autodl_watcher.collectors.platform import PlatformBrowserCollector
import test_collectors


class BrowserNetworkTest(unittest.TestCase):
    def test_filter_is_once_per_page_and_does_not_turn_off_http_cache(self):
        collector = PlatformBrowserCollector(test_collectors.PlatformClassificationV052Test._config())
        collector._context = Mock()
        page = Mock()
        collector._filter_monitor_page(page)
        collector._filter_monitor_page(page)
        collector._context.new_cdp_session.assert_called_once_with(page)
        calls = collector._context.new_cdp_session.return_value.send.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["Network.enable", "Network.setBlockedURLs"])
        self.assertEqual(calls[1].args[1], {"urls": ["*://hm.baidu.com/*"]})
        collector._context.route.assert_not_called()
        page.on.call_args.args[1]()
        self.assertEqual(collector._page_filters, {})

    def test_unsupported_filter_reports_limit_without_claiming_blocked_or_breaking_collection(self):
        collector = PlatformBrowserCollector(test_collectors.PlatformClassificationV052Test._config())
        collector._context = Mock()
        collector._context.new_cdp_session.return_value.send.side_effect = Error("unsupported")
        output = io.StringIO()
        with redirect_stdout(output):
            collector._filter_monitor_page(Mock())
        self.assertIn("过滤未启用", output.getvalue())
        self.assertEqual(collector._page_filters, {})
        collector._context.new_cdp_session.return_value.detach.assert_called_once()

    def test_same_round_occupancy_reuses_hosts_but_still_validates_each_modal(self):
        collector = PlatformBrowserCollector(test_collectors.PlatformClassificationV052Test._config())
        collector._page = Mock()
        modal = Mock()
        modal.locator.return_value.count.return_value = 0
        with patch.object(collector, "collect") as hosts, \
             patch.object(collector, "_find_occupancy_action") as action, \
             patch.object(collector, "_find_visible_occupancy_modal", return_value=modal), \
             patch.object(collector, "_close_occupancy_modal"), \
             patch("autodl_watcher.collectors.platform.validate_occupancy_snapshot", return_value=[]) as validate:
            for entry in ("autodl-203-1", "autodl-203-2"):
                collector.collect_occupancy(entry, expected_idle=0, expected_total=2, refresh_hosts=False)
            hosts.assert_not_called()  # 去掉两个无效的主机列表重复请求，未跳过占用接口。
            self.assertEqual(action.return_value.click.call_count, 2)
            self.assertEqual(validate.call_count, 2)
            self.assertEqual([call.kwargs["machine_name"] for call in validate.call_args_list], ["autodl-203-1", "autodl-203-2"])
            collector.collect_occupancy("autodl-203-1")
            hosts.assert_called_once()  # 独立入口保留原初始化行为。



if __name__ == "__main__":
    unittest.main()
