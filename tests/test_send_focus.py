"""发送回车链路（2026-12-08 根因修复）：焦点不丢、清空校验、按钮兜底。

背景：send_message 旧版直接 page.keyboard.press("Enter")，它发给"当前持焦
元素"——会话里的视频卡片/新消息渲染把焦点抢走后，回车打到别处：输入框文字
原地不动、无气泡、无报错（刘垒/E 两会话 3 次全灭、5 张现场截图的铁证）。

三道保险（全在 send_message 内）：
  1) box.press("Enter")：Playwright locator.press 先聚焦再按键；
  2) 回车后校验输入框清空，没清空 → 点发送按钮兜底（SEND_BUTTONS 候选）；
  3) _debug_shot 失败现场附带 document.activeElement 取证。
"""
import base64
import os
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from core.douyin import client as C
from webui.app import _humanize_log

TEXT = "续火花贴纸"
NAME = "刘垒"


# ------------------------------------------------------------------ 测试桩
class _FakeBox:
    """假输入框：记录 press/evaluate，文本状态由 page 的开关控制。"""

    def __init__(self, page):
        self.page = page
        self.text = ""
        self.press_calls: list[str] = []
        self.press_raises = False
        self.evaluate_log: list[str] = []

    def press(self, key):
        if self.press_raises:
            raise RuntimeError("press boom")
        self.press_calls.append(key)
        if self.page.clear_on_enter:
            self.text = ""

    def evaluate(self, js, arg=None):
        self.evaluate_log.append(js)
        if js == C._INSERT_TEXT_JS:
            self.text = arg if arg is not None else ""
            return True
        if js == C._DOM_ENTER_JS:
            if self.page.clear_on_enter:
                self.text = ""
            return True
        return True

    def inner_text(self):
        return self.text


class _FakeKeyboard:
    def __init__(self, page):
        self._page = page
        self.pressed: list[str] = []

    def press(self, key):
        if self._page.keyboard_raises:
            raise RuntimeError("kb boom")
        self.pressed.append(key)
        if self._page.clear_on_enter:
            self._page.box.text = ""

    def type(self, text, delay=0):  # execCommand 成功时不会走到这
        self._page.box.text = text


class _FakeBtn:
    def __init__(self, on_click):
        self._on_click = on_click

    def is_visible(self):
        return True

    def evaluate(self, js, *a):
        self._on_click()
        return 1


class _FakeBtns:
    def __init__(self, n, on_click):
        self._n = n
        self._on_click = on_click

    def count(self):
        return self._n

    def nth(self, i):
        return _FakeBtn(self._on_click)


class _FakePage:
    def __init__(self, *, clear_on_enter=True, clear_on_button=True,
                 press_raises=False, keyboard_raises=False, buttons=True):
        self.clear_on_enter = clear_on_enter
        self.clear_on_button = clear_on_button
        self.keyboard_raises = keyboard_raises
        self.buttons = buttons
        self.keyboard = _FakeKeyboard(self)
        self.box = _FakeBox(self)
        self.box.press_raises = press_raises
        self.locator_calls: list[str] = []

    def wait_for_timeout(self, ms):
        pass  # 假页面不真等

    def locator(self, sel):
        self.locator_calls.append(sel)
        if self.buttons and sel in C.SEND_BUTTONS:
            def _click():
                if self.clear_on_button:
                    self.box.text = ""
            return _FakeBtns(1, _click)
        return _FakeBtns(0, lambda: None)


def _run(page, bubbles, *, name=NAME, text=TEXT, send_wait_ms=None):
    """跑一遍 send_message，返回 (ok, evidence, detail, debug_shot_tags)。"""
    shots: list[str] = []
    stack = ExitStack()
    stack.enter_context(patch.object(C, "find_conversation", return_value=(object(), name)))
    stack.enter_context(patch.object(C, "_open_chat", return_value=True))
    stack.enter_context(patch.object(C, "_chat_title", return_value=name))
    stack.enter_context(patch.object(C, "_find_input", return_value=page.box))
    stack.enter_context(patch.object(C, "_count_sent", return_value=0))
    stack.enter_context(patch.object(C, "_bubbles", return_value=bubbles))
    stack.enter_context(
        patch.object(C, "_debug_shot", side_effect=lambda p, tag: shots.append(tag))
    )
    if send_wait_ms is not None:
        # 负值让回读 while 循环直接跳过，no-echo 测试不真等 14 秒
        stack.enter_context(patch.object(C, "SEND_WAIT_MS", send_wait_ms))
    with stack:
        ok, ev, detail = C.send_message(page, name, text)
    return ok, ev, detail, shots


def _echo(text=TEXT):
    return [{"text": text, "fromMe": True, "failed": False}]


# ------------------------------------------------------------------ 回车三级兜底
class TestEnterPath(unittest.TestCase):
    def test_locator_press_is_first_choice(self):
        # 首选 box.press（先聚焦再按键）：成功时根本不碰 page.keyboard
        page = _FakePage()
        ok, ev, _, _ = _run(page, _echo())
        self.assertTrue(ok)
        self.assertEqual(page.box.press_calls, ["Enter"])
        self.assertEqual(page.keyboard.pressed, [])

    def test_keyboard_fallback_when_locator_press_fails(self):
        # locator.press 抛异常 → 退回旧的 page.keyboard.press 路径
        page = _FakePage(press_raises=True)
        ok, ev, _, _ = _run(page, _echo())
        self.assertTrue(ok)
        self.assertEqual(page.keyboard.pressed, ["Enter"])

    def test_dom_enter_when_all_keyboard_paths_fail(self):
        # locator + keyboard 都挂 → DOM 合成回车兜底
        page = _FakePage(press_raises=True, keyboard_raises=True)
        ok, ev, _, _ = _run(page, _echo())
        self.assertTrue(ok)
        self.assertIn(C._DOM_ENTER_JS, page.box.evaluate_log)

    def test_all_three_fail_returns_error(self):
        # 三条回车路全断：报错返回，不再往下走
        page = _FakePage(press_raises=True, keyboard_raises=True)
        # DOM 回车也要挂：让 _DOM_ENTER_JS evaluate 抛错
        original = page.box.evaluate

        def boom(js, arg=None):
            if js == C._DOM_ENTER_JS:
                raise RuntimeError("dom boom")
            return original(js, arg)

        page.box.evaluate = boom
        ok, ev, detail, _ = _run(page, _echo())
        self.assertFalse(ok)
        self.assertIn("回车发送失败", detail)


# ------------------------------------------------------------------ 发送按钮兜底
class TestSendButtonFallback(unittest.TestCase):
    def test_uncleared_input_triggers_button_click(self):
        # 回车没送达（文本留在输入框）→ 自动点发送按钮，点完清空 → 成功
        page = _FakePage(clear_on_enter=False, clear_on_button=True)
        ok, ev, _, _ = _run(page, _echo())
        self.assertTrue(ok)
        # 确实去找了发送按钮（候选选择器进了 locator 调用）
        self.assertTrue(any(s in page.locator_calls for s in C.SEND_BUTTONS))

    def test_button_not_found_still_reads_bubbles(self):
        # 发送按钮候选全落空：不提前判死，气泡回读才是终审
        page = _FakePage(clear_on_enter=False, buttons=False)
        ok, ev, _, shots = _run(page, _echo())
        self.assertTrue(ok)  # 回读有气泡 → 成功
        self.assertEqual(shots, [])

    def test_no_echo_failure_saves_debug_shot(self):
        # 按钮也没救回来 + 回读无气泡 → 失败，现场截图必须留
        page = _FakePage(clear_on_enter=False, clear_on_button=False, buttons=True)
        ok, ev, detail, shots = _run(page, [], send_wait_ms=-10000)
        self.assertFalse(ok)
        self.assertIn("未见气泡回显", detail)
        self.assertEqual(shots, ["no-echo"])


# ------------------------------------------------------------------ 焦点取证
class TestDebugShotActiveElement(unittest.TestCase):
    def test_active_element_logged_on_failure(self):
        class _Cdp:
            def send(self, method, params):
                return {"data": base64.b64encode(b"jpeg").decode()}

            def detach(self):
                pass

        class _Ctx:
            def new_cdp_session(self, page):
                return _Cdp()

        class _P:
            context = _Ctx()

            def evaluate(self, js):
                return "DIV | msg-input | some-class | " + TEXT

        with tempfile.TemporaryDirectory() as d, \
                patch.dict(os.environ, {"SPARKFLOW_QR_DIR": d}), \
                self.assertLogs(C.log, level="INFO") as cm:
            C._debug_shot(_P(), "unit")
            shots = os.listdir(d)  # 必须在 with 内：退出时临时目录会被清理
        joined = "\n".join(cm.output)
        self.assertIn("activeElement", joined)
        self.assertIn("msg-input", joined)
        self.assertTrue(any(f.endswith(".jpg") for f in shots))


# ------------------------------------------------------------------ 能力与日志合同
class TestSendCapabilities(unittest.TestCase):
    def test_send_button_selectors_are_scoped(self):
        # 候选必须限定在私信浮层/输入区，避免点到页面别处的同名元素
        assert C.SEND_BUTTONS
        assert all(
            s.startswith('[data-e2e="im-dialog"]') or s.startswith('[data-e2e="msg-input"]')
            for s in C.SEND_BUTTONS
        )
        # 兜底点击是 DOM 事件驱动（Xvfb 里鼠标不可靠）
        assert "dispatchEvent" in C._DOM_CLICK_JS

    def test_new_send_logs_stay_noise_filtered(self):
        # 新增日志不能漏进用户 UI：已回车发送* 中间态一律过滤，
        # 未进白名单的兜底诊断同样过滤（webui _humanize_log 合同）。
        noise = [
            ("douyin.client", "已回车发送（locator.press）"),
            ("douyin.client", "已回车发送（dom）"),
            ("douyin.client", "回车后输入框未清空，改点发送按钮兜底"),
            ("douyin.client", "发送按钮兜底失败：候选选择器都没点到"),
        ]
        for name, raw in noise:
            self.assertIsNone(_humanize_log(name, raw), f"{name}: {raw}")


if __name__ == "__main__":
    unittest.main()
