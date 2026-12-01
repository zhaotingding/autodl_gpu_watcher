import json
import subprocess
import unittest
from unittest.mock import Mock, patch

from autodl_watcher import remote_probe
from autodl_watcher.training_config import TrainingServer


class RemoteHealthTest(unittest.TestCase):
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
