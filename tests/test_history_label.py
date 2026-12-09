"""最近记录接口：界面要显示账号名/好友名，不是 douyin-aff1b259 这种内部 ID。"""
import os
import unittest
from unittest.mock import patch

from webui.app import history

CONFIG = {
    "accounts": [
        {"id": "douyin-aff1b259", "label": "主号", "worker": "noop", "targets": ["dy-f9e7470efe"]},
    ],
    "targets": [
        {"id": "dy-f9e7470efe", "label": "小赵"},
    ],
}

ROW = {
    "account_id": "douyin-aff1b259",
    "target_id": "dy-f9e7470efe",
    "day": "2026-12-09",
    "status": "sent",
    "evidence": "page_echo",
    "detail": "已发送给 小赵，页面已回显",
}


class _FakeClient:
    host = "127.0.0.1"


class _FakeRequest:
    method = "GET"
    headers = {"authorization": "Bearer hist-test"}
    client = _FakeClient()


class TestHistoryLabels(unittest.TestCase):
    def _call(self, rows, cfg=CONFIG):
        with patch.dict(os.environ, {"SPARKFLOW_UI_TOKEN": "hist-test"}), \
                patch("webui.app.StateStore") as store, \
                patch("webui.app.load_config", return_value=cfg):
            store.return_value.history.return_value = [dict(r) for r in rows]
            return history(_FakeRequest())

    def test_labels_replace_internal_ids(self):
        out = self._call([ROW])
        self.assertEqual(out[0]["account_label"], "主号")
        self.assertEqual(out[0]["target_label"], "小赵")
        # 原始 ID 还得留着：前端悬停显示、日志排障都要用
        self.assertEqual(out[0]["account_id"], "douyin-aff1b259")
        self.assertEqual(out[0]["target_id"], "dy-f9e7470efe")

    def test_unknown_ids_fall_back_to_raw(self):
        """账号已删除、好友已移除时，历史记录仍要能打开。"""
        row = dict(ROW, account_id="douyin-gone", target_id="dy-gone")
        out = self._call([row])
        self.assertEqual(out[0]["account_label"], "douyin-gone")
        self.assertEqual(out[0]["target_label"], "dy-gone")

    def test_broken_config_does_not_break_history(self):
        with patch.dict(os.environ, {"SPARKFLOW_UI_TOKEN": "hist-test"}), \
                patch("webui.app.StateStore") as store, \
                patch("webui.app.load_config", side_effect=RuntimeError("配置损坏")):
            store.return_value.history.return_value = [dict(ROW)]
            out = history(_FakeRequest())
        self.assertEqual(out[0]["account_label"], "douyin-aff1b259")


if __name__ == "__main__":
    unittest.main()
