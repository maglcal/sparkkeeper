"""前台运行日志接口：日志翻译与过滤。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from webui.app import _humanize_log, logs


class _FakeClient:
    host = "127.0.0.1"


class _FakeRequest:
    method = "GET"
    headers = {"authorization": "Bearer logs-test"}


class TestHumanizeLog(unittest.TestCase):
    def test_relevant_events_become_human(self):
        cases = [
            ("cron", "已到每天发送时间，开始一轮调度", "到点"),
            ("scheduler", "调度完成：[{'account_id': 'douyin-main', 'skipped': 1, 'sent': 0, 'failed': 0, 'uncertain': 0, 'errors': []}]", "跳过"),
            ("douyin.client", "私信浮层状态：logged_in 会话列表可见（18 项）", "18"),
            ("douyin.client", "已发送给 丶示例，页面已回显", "丶示例"),
            ("webui", "火花抓取完成 job=451bada93192 会话数=18", "共 18 个会话"),
        ]
        for name, raw, expect in cases:
            out = _humanize_log(name, raw)
            self.assertIsNotNone(out, f"{name}: {raw}")
            self.assertIn(expect, out)

    def test_noise_is_filtered(self):
        noise = [
            ("douyin.session", "启动浏览器 profile=/app/var/xxx"),
            ("scheduler", "dispatch.enabled=false，跳过"),
            ("douyin.client", "已回车发送（keyboard）"),
            ("douyin.login", "dbus 噪音"),
            ("webui", "GET /api/status 200"),
        ]
        for name, raw in noise:
            self.assertIsNone(_humanize_log(name, raw), f"{name}: {raw}")

    def test_new_skip_categories_are_spelled_out(self):
        """新格式日志要把「已完成/失败待重试/用尽」分开说，不许混成「已处理过」。"""
        raw = (
            "调度完成：[{'account_id': 'acc', 'skipped': 6, 'sent': 0, 'failed': 0, 'uncertain': 0, "
            "'skipped_done': 3, 'skipped_cooling': 2, 'skipped_exhausted': 1, 'errors': []}]"
        )
        out = _humanize_log("scheduler", raw)
        self.assertIn("已完成 3 个", out)
        self.assertIn("失败待重试 2 个", out)
        self.assertIn("重试次数已用尽 1 个", out)
        self.assertNotIn("今天已处理过", out)

    def test_old_format_log_still_translates(self):
        """历史日志行没有细分字段，仍按老文案翻译，不能变成 None。"""
        raw = (
            "调度完成：[{'account_id': 'acc', 'skipped': 1, 'sent': 0, 'failed': 0, "
            "'uncertain': 0, 'errors': []}]"
        )
        out = _humanize_log("scheduler", raw)
        self.assertIn("跳过 1 个（今天已处理过）", out)

    def test_degraded_warning_is_kept_and_translated(self):
        """登录态降级是关键告警：两个 logger 的文案都必须进前台并带 🔴。"""
        cases = [
            ("douyin.client",
             "登录态疑似降级：会话列表只读到 4 项（判定线 8 项），登录态可能被抖音降级，"
             "请到 WebUI 账号区重新扫码登录"),
            ("webui",
             "登录态疑似降级：本次只抓到 4 个会话（判定线 8），请重新扫码登录"),
        ]
        for name, raw in cases:
            out = _humanize_log(name, raw)
            self.assertIsNotNone(out, f"{name}: {raw}")
            self.assertIn("🔴", out)
            self.assertIn("降级", out)
            self.assertIn("重新扫码登录", out)


class TestLogsEndpoint(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {
            "SPARKFLOW_UI_TOKEN": "logs-test",
            "SPARKFLOW_GATEWAY_MODE": "0",
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reads_tail_and_filters(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sparkflow.log"
            p.write_text(
                "\n".join([
                    "2026-12-05 00:12:29,001 INFO [douyin.client] 已发送给 丶示例，页面已回显",
                    "2026-12-05 00:12:30,002 INFO [douyin.login] 某条噪音",
                    "2026-12-05 00:13:56,003 INFO [cron] 已到每天发送时间，开始一轮调度",
                    "2026-12-05 00:14:26,004 INFO [scheduler] 调度完成：[{'account_id': 'douyin-main', 'skipped': 1, 'sent': 0, 'failed': 0, 'uncertain': 0, 'errors': []}]",
                ]),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"SPARKFLOW_LOG_DIR": d}):
                rows = logs(_FakeRequest(), limit=20)
            self.assertEqual(len(rows), 3)
            self.assertTrue(all("time" in r and "text" in r for r in rows))
            self.assertTrue(any("丶示例" in r["text"] for r in rows))
            self.assertTrue(any("到点" in r["text"] for r in rows))

    def test_repeated_polls_are_collapsed(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sparkflow.log"
            p.write_text(
                "\n".join([
                    f"2026-12-05 00:{i:02d}:00,001 INFO [cron] 已到每天发送时间，开始一轮调度"
                    for i in range(5)
                ]),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"SPARKFLOW_LOG_DIR": d}):
                rows = logs(_FakeRequest(), limit=20)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["count"], 5)

    def test_no_log_file_returns_empty(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ, {"SPARKFLOW_LOG_DIR": d}):
                self.assertEqual(logs(_FakeRequest(), limit=20), [])
