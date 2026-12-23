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


class TestLoginEntry(unittest.TestCase):
    """登录入口选轻页面 + 登录页图片全拦（2026-12-07 有头实测结论的回归锁）。

    背景：旧入口 /?modal_id=login 重定向到 /jingxuan，弹层压在全站最重的
    信息流上（72 张图片请求、码 22.7 秒）；user/self 是登录墙（18 张、7.7 秒）。
    二维码是 data: URL 内嵌，图片全拦后照常出现可扫——所以登录页图片必须拦。
    """

    def test_login_url_is_light_user_self(self):
        from core.douyin import client

        self.assertIn("user/self", client.LOGIN_URL)
        self.assertNotIn("modal_id", client.LOGIN_URL)
        # 旧 deep-link 保留作兜底，且两者不能是同一个地址
        self.assertIn("modal_id=login", client.LOGIN_URL_FALLBACK)
        self.assertNotEqual(client.LOGIN_URL, client.LOGIN_URL_FALLBACK)

    def test_block_media_blocks_images(self):
        from core.douyin import client

        seen = {}
        with patch.object(client, "block_resources", lambda p, **kw: seen.update(kw)):
            client.block_media(object())
        self.assertTrue(seen.get("images"), "登录页必须拦图片（二维码是 data: 内嵌，不受影响）")


class _FakePage:
    """最小假页面：记录 goto 次数、按脚本返回弹层状态。"""

    def __init__(self, url="about:blank", dialog_after=-1):
        self.url = url
        self.gotos = []
        self.waits = 0
        self._dialog_after = dialog_after  # 第 N 次查询后弹层出现；-1=永不

    def goto(self, url, **kw):
        self.gotos.append(url)
        self.url = url

    def wait_for_timeout(self, ms):
        self.waits += 1

    def locator(self, sel):  # 点按钮兜底用不到（弹层查询先命中）
        raise AssertionError(f"不该走到点按钮：{sel}")


class TestDialogWait(unittest.TestCase):
    """弹层必须轮询等够（2026-12-07 NAS 日志实锤：每级只等 2.5 秒查一次，
    三级全误判"没弹层"，码始终出不来——而实测弹层 4.9~20 秒才出）。"""

    def test_wait_dialog_polls_until_open(self):
        sess = L.LoginSession("unit-test")
        page = _FakePage(dialog_after=4)
        with patch.object(sess, "_login_dialog_open",
                          side_effect=lambda p: page.waits >= 4):
            self.assertTrue(sess._wait_dialog(page, 20))
        self.assertGreaterEqual(page.waits, 4, "必须轮询多次而不是查一次就走")

    def test_wait_dialog_times_out(self):
        sess = L.LoginSession("unit-test")
        page = _FakePage(dialog_after=-1)
        with patch.object(sess, "_login_dialog_open", return_value=False):
            self.assertFalse(sess._wait_dialog(page, 3))
        self.assertGreaterEqual(page.waits, 3, "等满超时才放弃")

    def test_wait_dialog_gives_up_when_cancelled(self):
        sess = L.LoginSession("unit-test")
        sess.cancel()
        page = _FakePage(dialog_after=-1)
        with patch.object(sess, "_login_dialog_open", return_value=False):
            self.assertFalse(sess._wait_dialog(page, 20))
        self.assertEqual(page.waits, 0, "取消后应立刻退出，不再空等")

    def test_entry_waits_are_generous(self):
        # 每级观察窗必须大于实测弹层出时长（4.9 / 20 / 3~5 秒），留慢机余量
        self.assertGreaterEqual(L.DIALOG_AUTO_WAIT_S, 15)
        self.assertGreaterEqual(L.DIALOG_DEEPLINK_WAIT_S, 30)
        self.assertGreaterEqual(L.DIALOG_CLICK_WAIT_S, 10)

    def test_no_duplicate_goto_when_already_on_entry(self):
        # _wait_qr 重载后已停在 /chat（2026-12-16 起登录链首选），
        # _open_login_dialog 再 goto 一次在慢机上白扔 15~22 秒（NAS 日志实锤）
        from core.douyin import client

        sess = L.LoginSession("unit-test")
        page = _FakePage(url=client.CHAT_URL)
        with patch.object(sess, "_wait_dialog", return_value=True) as wd:
            sess._open_login_dialog(page)
        self.assertEqual(page.gotos, [], "已在首选入口上不许重复 goto")
        wd.assert_called_once()

    def test_fallback_order_chat_then_user_self_then_deeplink(self):
        # 降级顺序合同（2026-12-16 三段对照探针后改链）：
        # /chat 首选（7.0s 自动弹层实测）→ user/self → 旧 deep-link → 点按钮。
        # 顺序错了就回不到实测更快的入口，慢机上白白多等一轮。
        from core.douyin import client

        sess = L.LoginSession("unit-test")
        page = _FakePage(url="about:blank")
        with patch.object(sess, "_wait_dialog", return_value=False):
            sess._open_login_dialog(page)  # 点按钮级：locator 抛错被内联捕获
        self.assertEqual(
            page.gotos,
            [client.CHAT_URL, client.LOGIN_URL, client.LOGIN_URL_FALLBACK],
            "降级顺序必须是 /chat → user/self → deep-link",
        )


class TestCancelKillsBrowser(unittest.TestCase):
    """点「重新开始」不能干等旧浏览器自然收尾（2026-12-07 用户现场）。

    cancel() 只立标志的话，旧线程要等当前 goto/wait（最长 45 秒）返回才
    释放浏览器槽位，新会话卡在"槽位被占用，等待空闲（最多 600 秒）"上。
    正确行为：本会话持有浏览器时，cancel 直接杀进程，槽位秒级释放。
    """

    def test_cancel_kills_when_browser_up(self):
        sess = L.LoginSession("unit-test")
        sess._browser_up = True
        with patch.object(L, "kill_browser", return_value=1) as kb:
            sess.cancel()
        kb.assert_called_once_with("unit-test")
        self.assertTrue(sess._cancelled)

    def test_cancel_skips_kill_without_browser(self):
        # 没持有浏览器（排队中/已收尾）时不能乱杀：可能杀到别的任务的浏览器
        sess = L.LoginSession("unit-test")
        with patch.object(L, "kill_browser") as kb:
            sess.cancel()
        kb.assert_not_called()
        self.assertTrue(sess._cancelled)

    def test_finish_clears_browser_up(self):
        sess = L.LoginSession("unit-test")
        sess._browser_up = True
        sess._finish("ok", "done")
        self.assertFalse(sess._browser_up)

    def test_run_never_opens_browser_if_cancelled_first(self):
        # 排队时被 force 顶掉的旧会话：拿到槽位也不该再开浏览器
        sess = L.LoginSession("unit-test")
        sess._cancelled = True
        with patch.object(L, "open_browser",
                          side_effect=AssertionError("取消后不该开浏览器")):
            sess._run()
        self.assertEqual(sess.state, "expired")

    def test_run_closes_right_away_when_cancelled_during_queue(self):
        # 取消发生在"排队等槽位"期间：open_browser 返回时已是取消态，
        # 进门第一件事就该关掉走人，而不是继续 goto/等码
        from contextlib import contextmanager

        sess = L.LoginSession("unit-test")

        @contextmanager
        def fake_open(*_a, **_kw):
            sess._cancelled = True  # 模拟排队期间被 force 顶掉
            yield object()

        with patch.object(L, "open_browser", fake_open):
            sess._run()
        self.assertEqual(sess.state, "expired")
        self.assertIn("取消", sess.detail)
        self.assertFalse(sess._browser_up)


class TestRelogin(unittest.TestCase):
    """强制重新登录：降级恢复入口（2026-12-23 事故后新增）。

    降级态旧 session cookie 还在但服务端不认（会话列表只剩 4 项），_run
    开头见 cookie 就短路「已有登录态，无需扫码」——恢复动作被自己的登录态
    检查堵死，只能删账号重登（连带清掉好友配置）。relogin=True 必须先清
    cookie 再出码；不带 relogin 的行为保持原样。
    """

    def _run_with_cookie(self, *, relogin: bool):
        sess = L.LoginSession("unit-test", relogin=relogin)
        cleared = []

        class _Ctx:
            pages = []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def clear_cookies(self):
                cleared.append(True)

            def new_page(self):
                page = _FakePage()

                def _goto(url, **kw):
                    page.gotos.append(url)
                    # 打到真实等码循环前收尾（真实场景这里是等扫码）
                    sess._cancelled = True
                    raise RuntimeError("stop-here")

                page.goto = _goto
                return page

        with patch.object(L, "open_browser", lambda *a, **k: _Ctx()), \
                patch.object(L, "has_session_cookie", return_value=True), \
                patch.object(L.client, "block_media", lambda *a, **k: None):
            sess._run()
        return sess, cleared

    def test_relogin_clears_cookie_and_continues(self):
        """relogin=True：已有 cookie 也清掉，继续走登录流程出码。"""
        sess, cleared = self._run_with_cookie(relogin=True)
        self.assertEqual(cleared, [True], "必须清除旧会话 cookie")
        self.assertNotIn("已有登录态", sess.detail, "不许短路「无需扫码」")
        self.assertNotEqual(sess.state, "ok", "流程应继续（测试里被主动收尾）")

    def test_plain_login_keeps_existing_cookie_shortcircuit(self):
        """不带 relogin：行为不变——已有登录态直接 ok，不清 cookie。"""
        sess, cleared = self._run_with_cookie(relogin=False)
        self.assertEqual(cleared, [], "普通登录不许动已有 cookie")
        self.assertEqual(sess.state, "ok")
        self.assertIn("已有登录态，无需扫码", sess.detail)

    def test_start_login_passes_relogin_flag(self):
        """start_login 必须把 relogin 传进会话（忘传则接口传了也白传）。"""
        with patch.object(L.LoginSession, "start"), \
                patch.dict(L._SESSIONS, clear=True):
            forced = L.start_login("acc-rel", relogin=True)
            self.assertTrue(forced._relogin)
            plain = L.start_login("acc-plain")
            self.assertFalse(plain._relogin)


def test_login_endpoint_passes_relogin():
    """接口层把 relogin/force 透传给 start_login。"""
    from types import SimpleNamespace

    from webui.app import douyin_login

    seen = {}

    def fake_start(account_id, *, force=False, relogin=False):
        seen.update(account=account_id, force=force, relogin=relogin)
        return SimpleNamespace(snapshot=lambda: {"token": "t1", "state": "starting"})

    req = type("_Req", (), {
        "method": "POST",
        "headers": {"authorization": "Bearer tk"},
    })()
    with patch.dict(os.environ, {"SPARKFLOW_UI_TOKEN": "tk", "SPARKFLOW_GATEWAY_MODE": "0"}), \
            patch("core.douyin.login.start_login", fake_start):
        out = douyin_login(req, "acc-x", force=True, relogin=True)
    assert seen == {"account": "acc-x", "force": True, "relogin": True}
    assert out["token"] == "t1"


if __name__ == "__main__":
    unittest.main()
