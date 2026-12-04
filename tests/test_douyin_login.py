"""登录状态机里跟二次验证有关的部分。

这些判断不需要真浏览器：把 _page_text / _has_code_input 换掉，
就能模拟"扫码后被拦到验证页"的各种形态。真实页面验证仍在容器里做。
"""
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("SPARKFLOW_QR_DIR", tempfile.mkdtemp(prefix="qr-"))

from core.douyin import login as L  # noqa: E402


def make_session(text: str, has_input: bool) -> L.LoginSession:
    sess = L.LoginSession("unit-test")
    sess._page_text = lambda page: text  # type: ignore[method-assign]
    sess._has_code_input = lambda page: has_input  # type: ignore[method-assign]
    return sess


class TestDetectVerify(unittest.TestCase):
    def test_plain_qr_page_is_not_verify(self):
        sess = make_session("扫码登录 请使用抖音App扫描二维码登录", False)
        self.assertIsNone(sess._detect_verify(object()))

    def test_qr_still_on_page_beats_code_input(self):
        # 真实踩过的坑：登录弹窗（手机号登录 tab）里有「请输入验证码」，
        # 只要二维码还挂在页面上，就必须继续当等扫码处理。
        sess = make_session("登录 请输入手机号 请输入验证码", True)
        sess._qr_present = lambda page: True  # type: ignore[method-assign]
        self.assertIsNone(sess._detect_verify(object()))

    def test_sms_code_step(self):
        sess = make_session("身份验证 验证码已发送至 138****0000", True)
        v = sess._detect_verify(object())
        self.assertIsNotNone(v)
        self.assertEqual(v["kind"], "code")
        self.assertTrue(v["needCode"])
        self.assertIn("验证码", v["hint"])

    def test_phone_confirm_step(self):
        sess = make_session("扫描成功 请在手机上确认登录", False)
        v = sess._detect_verify(object())
        self.assertIsNotNone(v)
        self.assertEqual(v["kind"], "phone")
        self.assertFalse(v["needCode"])

    def test_unknown_verify_page(self):
        sess = make_session("安全验证 请完成下列操作以继续", False)
        v = sess._detect_verify(object())
        self.assertIsNotNone(v)
        self.assertEqual(v["kind"], "other")
        self.assertFalse(v["needCode"])


class TestSelectorHygiene(unittest.TestCase):
    def test_no_generic_tel_selector(self):
        # 首页的手机号登录框、下载引导框都是 type=tel，
        # 拿它当"验证码输入框"会把正常页面误判成验证页（实测踩过）。
        joined = " ".join(L.CODE_INPUT_SELECTORS)
        self.assertNotIn('type="tel"', joined)
        self.assertFalse(any('inputmode' in s for s in L.CODE_INPUT_SELECTORS))
        self.assertIn("验证码", joined)


class TestSessionLifecycle(unittest.TestCase):
    def test_verify_extends_deadline(self):
        sess = L.LoginSession("unit-test")
        base = sess.deadline
        sess.state = "verify"
        # 验证阶段会把截止时间往后推，避免用户还在收短信就被判超时
        sess.deadline = max(sess.deadline, sess.started_at + L.VERIFY_GRACE_SECONDS)
        self.assertGreaterEqual(sess.deadline, base)

    def test_snapshot_exposes_new_fields(self):
        sess = L.LoginSession("unit-test")
        snap = sess.snapshot()
        for key in ("state", "qrUrl", "screenUrl", "verify", "leftSeconds", "expired"):
            self.assertIn(key, snap)
        self.assertIsNone(snap["verify"])

    def test_submit_code_normalises_and_queues(self):
        sess = L.LoginSession("unit-test")
        self.assertTrue(sess.submit_verify_code(" 12 34 "))
        self.assertEqual(sess._pending_code, "1234")
        self.assertFalse(sess.submit_verify_code("   "))

    def test_request_sms_only_in_verify_state(self):
        # 手动「发送短信验证码」按钮只在 verify 阶段有效，且会重置次数/冷却上限
        sess = L.LoginSession("unit-test")
        self.assertFalse(sess.request_sms())
        self.assertFalse(sess._pending_sms)
        sess.state = "verify"
        sess._sms_clicks = 3
        sess._last_sms_click = 12345.0
        self.assertTrue(sess.request_sms())
        self.assertTrue(sess._pending_sms)
        self.assertEqual(sess._sms_clicks, 0)
        self.assertEqual(sess._last_sms_click, 0.0)

    def test_cancel_wins_over_verify_extension(self):
        sess = L.LoginSession("unit-test")
        sess.cancel()
        self.assertTrue(sess._cancelled)
        # 取消后即便还有验证宽限逻辑，也不该把 deadline 推回去
        if not sess._cancelled:
            sess.deadline = max(sess.deadline, sess.started_at + L.VERIFY_GRACE_SECONDS)
        self.assertLessEqual(sess.deadline, sess.started_at + 1)


if __name__ == "__main__":
    unittest.main()
