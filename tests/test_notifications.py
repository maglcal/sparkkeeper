import os
import unittest
from unittest.mock import patch

from core import notifications as N


class TestBark(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "notifications": {
                "enabled": True,
                "events": ["task.failed", "patrol.failed"],
                "channels": {
                    "bark": {
                        "enabled": True,
                        "baseUrlEnv": "SPARKFLOW_BARK_BASE_URL",
                        "deviceKeyEnv": "SPARKFLOW_BARK_DEVICE_KEY",
                        "group": "sparkflow",
                        "level": "active",
                    }
                },
            }
        }

    def test_bark_v2_payload(self):
        env = {"SPARKFLOW_BARK_BASE_URL": "https://api.day.app/", "SPARKFLOW_BARK_DEVICE_KEY": "k123"}
        with patch.dict(os.environ, env), patch.object(N.httpx, "post") as post:
            post.return_value = type("R", (), {"status_code": 200})()
            ok = N.notify(self.cfg, "task.failed", "2 个目标发送失败")
            self.assertTrue(ok)
            args, kwargs = post.call_args
            self.assertEqual(args[0], "https://api.day.app/push")
            body = kwargs["json"]
            self.assertEqual(body["device_key"], "k123")
            self.assertEqual(body["title"], "任务失败")
            self.assertEqual(body["body"], "2 个目标发送失败")
            self.assertEqual(body["group"], "sparkflow")
            self.assertEqual(body["level"], "active")

    def test_bark_missing_credentials_skips(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(N.httpx, "post") as post:
            ok = N.notify(self.cfg, "task.failed", "x")
            self.assertFalse(ok)
            post.assert_not_called()

    def test_bark_bad_url_skips(self):
        env = {"SPARKFLOW_BARK_BASE_URL": "ftp://x", "SPARKFLOW_BARK_DEVICE_KEY": "k"}
        with patch.dict(os.environ, env), patch.object(N.httpx, "post") as post:
            self.assertFalse(N.notify(self.cfg, "task.failed", "x"))
            post.assert_not_called()

    def test_event_not_subscribed(self):
        with patch.object(N.httpx, "post") as post:
            self.assertFalse(N.notify(self.cfg, "daily.summary", "x"))
            post.assert_not_called()

    def test_multi_channel_any_success(self):
        cfg = {
            "notifications": {
                "enabled": True,
                "events": ["task.failed"],
                "channels": {
                    "bark": {
                        "enabled": True,
                        "baseUrlEnv": "SPARKFLOW_BARK_BASE_URL",
                        "deviceKeyEnv": "SPARKFLOW_BARK_DEVICE_KEY",
                    },
                    "webhook": {"enabled": True, "urlEnv": "SPARKFLOW_NOTIFY_WEBHOOK_URL"},
                },
            }
        }
        env = {
            "SPARKFLOW_BARK_BASE_URL": "",
            "SPARKFLOW_BARK_DEVICE_KEY": "",
            "SPARKFLOW_NOTIFY_WEBHOOK_URL": "https://example.com/hook",
        }
        with patch.dict(os.environ, env), patch.object(N.httpx, "post") as post:
            post.return_value = type("R", (), {"status_code": 204})()
            self.assertTrue(N.notify(cfg, "task.failed", "x"))
            self.assertEqual(post.call_count, 1)
            self.assertEqual(post.call_args.args[0], "https://example.com/hook")


    def test_private_config_credentials_fallback(self):
        cfg = {
            "notifications": {
                "enabled": True,
                "events": ["task.completed"],
                "channels": {
                    "bark": {
                        "enabled": True,
                        "baseUrl": "https://api.day.app",
                        "deviceKey": "private-key",
                    },
                    "webhook": {"enabled": True, "url": "https://example.com/hook"},
                },
            }
        }
        with patch.dict(os.environ, {}, clear=True), patch.object(N.httpx, "post") as post:
            post.return_value = type("R", (), {"status_code": 200})()
            self.assertTrue(N.notify(cfg, "task.completed", "done"))
            self.assertEqual(post.call_count, 2)
            bark_body = post.call_args_list[0].kwargs["json"]
            self.assertEqual(bark_body["device_key"], "private-key")

    def test_env_credentials_override_private_config(self):
        cfg = {
            "notifications": {
                "enabled": True,
                "events": ["task.failed"],
                "channels": {
                    "webhook": {"enabled": True, "url": "https://old.example.com/hook"}
                },
            }
        }
        env = {"SPARKFLOW_NOTIFY_WEBHOOK_URL": "https://new.example.com/hook"}
        with patch.dict(os.environ, env), patch.object(N.httpx, "post") as post:
            post.return_value = type("R", (), {"status_code": 200})()
            self.assertTrue(N.notify(cfg, "task.failed", "x"))
            self.assertEqual(post.call_args.args[0], "https://new.example.com/hook")


if __name__ == "__main__":
    unittest.main()
