"""原生表情发送：消息选择归一与能力存在性的纯函数回归。

send_sticker 的真页面链路要真浏览器 + 真抖音页面，不在单测范围；这里锁住：
  - worker 侧的分发逻辑（payload.sticker > payload.text > 消息池）；
  - client 侧关键入口确实存在，防止后续重构把表情链路弄丢；
  - 图片放行参数（2026-12-11 事故：图片拦截 → 面板全裂 → 同日 7 连败）；
  - 缩略图观测助手与失败 detail 的取证统计（定性抓手，不能丢）。
"""
from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import patch

from core.douyin import client
from core.models import Account, Target
from core.workers import douyin_worker as DW
from core.workers.douyin_worker import DouyinWorker, _as_message


def _t(payload: dict) -> Target:
    return Target(id="dy-x", label="x", payload=payload)


# ---------------------------------------------------------------- _pick_message
def test_payload_sticker_beats_text():
    w = DouyinWorker(options={})
    msg = w._pick_message(_t({"friend": "x", "sticker": "比心", "text": "在"}))
    assert msg == {"type": "sticker", "name": "比心"}


def test_payload_text_when_no_sticker():
    w = DouyinWorker(options={})
    msg = w._pick_message(_t({"friend": "x", "text": "在吗"}))
    assert msg == {"type": "text", "text": "在吗"}


def test_empty_payload_falls_to_default_pool():
    w = DouyinWorker(options={})
    msg = w._pick_message(_t({"friend": "x"}))
    assert msg["type"] == "text"
    assert msg["text"] in ("在", "1", "今日打卡")


def test_pool_sticker_entry():
    w = DouyinWorker(options={"messages": [{"type": "sticker", "name": "续火花"}]})
    msg = w._pick_message(_t({"friend": "x"}))
    assert msg == {"type": "sticker", "name": "续火花"}


def test_pool_plain_string_entry():
    w = DouyinWorker(options={"messages": ["早"]})
    assert w._pick_message(_t({"friend": "x"})) == {"type": "text", "text": "早"}


def test_pool_sticker_without_name_falls_back_to_text():
    w = DouyinWorker(options={"messages": [{"type": "sticker"}]})
    msg = w._pick_message(_t({"friend": "x"}))
    assert msg == {"type": "text", "text": "在"}


def test_pool_entry_with_text_uses_text():
    w = DouyinWorker(options={"messages": [{"text": "打卡"}]})
    assert w._pick_message(_t({"friend": "x"})) == {"type": "text", "text": "打卡"}


# ---------------------------------------------------------------- _as_message
def test_as_message_string_and_none():
    assert _as_message("在") == {"type": "text", "text": "在"}
    assert _as_message("") == {"type": "text", "text": "在"}
    assert _as_message(None) == {"type": "text", "text": "在"}


# ---------------------------------------------------------------- 能力存在性
def test_client_exposes_sticker_entrypoints():
    assert callable(client.send_sticker)
    assert callable(client._open_sticker_panel)
    assert client.STICKER_BUTTONS and client.STICKER_PANELS
    # 面板/按钮候选必须限定作用域，避免点到页面别处的同名元素。
    # 两种合法前缀（2026-12-16 /chat 直达上线）：
    #   - im-dialog：私信浮层（老链路）
    #   - msg-input / semi-modal：/chat 整页 IM（无 im-dialog 容器，
    #     按钮在 msg-input 内、面板在 semi-modal portal 下，探针 v11 实测）
    assert all(
        s.startswith('[data-e2e="im-dialog"]') or s.startswith('[data-e2e="msg-input"]')
        for s in client.STICKER_BUTTONS
    )
    assert all(
        s.startswith('[data-e2e="im-dialog"]') or s.startswith('.semi-modal ')
        for s in client.STICKER_PANELS
    )


def test_locate_sticker_js_is_nontrivial():
    js = client._LOCATE_STICKER_JS
    assert "emojiPanel" in js          # 面板定位
    # 定位后打标、不点击（2026-12-11 探针 v32 定案，推翻 v8）：发送处理器
    # 挂在表情项子元素 imgBox 上且不查 isTrusted，打标必须打到 imgBox，
    # 点击由 Python 侧合成派发（_SYN_STICKER_CLICK_JS）
    assert "data-sp-sticker-target" in js
    assert "imgBox" in js              # 打标目标是发送处理器所在的子元素
    assert "dispatchEvent" not in js   # 派发逻辑必须已移出定位 JS
    assert "fallbackIndex" in js       # 序号兜底
    assert "scrollTop" in js           # 虚拟渲染滚动重找
    # /chat 整页 IM 的面板候选必须在 JS 里，与 Python 侧 STICKER_PANELS 对齐
    # （2026-12-17 贴纸首跑实锤：只改了常量、漏了这个内联 JS → sticker-not-found）
    assert '.semi-modal [class*="emojiPanel"]' in js


# ------------------------------------------------- 图片放行（2026-12-11 事故）
def _run_worker_send(payload: dict):
    """跑一次 DouyinWorker.send，返回 (result, open_im 的调用参数)。"""
    captured: dict = {}

    def fake_open_im(page, *, wait_ms=None, block_images=None):
        captured["block_images"] = block_images
        return client.LoginState("logged_in", "ok")

    class _Ctx:
        pages = [object()]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    with ExitStack() as stack:
        stack.enter_context(patch.object(DW, "open_browser", lambda *a, **k: _Ctx()))
        stack.enter_context(patch.object(DW, "profile_ready", lambda *a, **k: True))
        stack.enter_context(patch.object(client, "open_im", fake_open_im))
        stack.enter_context(patch.object(client, "read_streak", lambda *a, **k: None))
        stack.enter_context(
            patch.object(client, "send_sticker",
                         lambda *a, **k: (True, "page_echo", "ok")))
        stack.enter_context(
            patch.object(client, "send_message",
                         lambda *a, **k: (True, "page_echo", "ok")))
        worker = DW.DouyinWorker(options={})
        result = worker.send(
            Account(id="acc", label="acc", worker="douyin"),
            Target(id="dy-t", label="好友", payload=payload),
        )
    return result, captured


def test_worker_sticker_send_allows_images():
    """表情面板缩略图是网络图片：发表情必须放行图片（拦截=面板全裂=发不出）。"""
    result, cap = _run_worker_send({"friend": "x", "sticker": "续火花"})
    assert result.ok, result.detail
    assert cap["block_images"] is False


def test_worker_text_send_keeps_images_blocked():
    """文字通道用不到图片，维持默认拦截省渲染内存。"""
    result, cap = _run_worker_send({"friend": "x", "text": "在"})
    assert result.ok, result.detail
    assert cap["block_images"] is True


# ------------------------------------------------------ 缩略图观测助手
class _FakePanel:
    """假表情面板：evaluate 按次序返回预设的 [loaded, total]。"""

    def __init__(self, samples):
        self._samples = list(samples)
        self.calls = 0

    def evaluate(self, js):
        i = min(self.calls, len(self._samples) - 1)
        self.calls += 1
        return self._samples[i]


class _ThumbPage:
    def __init__(self):
        self.waits = 0

    def wait_for_timeout(self, ms):
        self.waits += 1


def test_sticker_thumbs_without_panel_is_zero():
    with patch.object(client, "_sticker_panel", return_value=None):
        assert client._sticker_thumbs(object()) == (0, 0)


def test_wait_sticker_thumbs_stops_after_first_load():
    panel = _FakePanel([[0, 24], [3, 24]])
    page = _ThumbPage()
    with patch.object(client, "_sticker_panel", return_value=panel):
        assert client._wait_sticker_thumbs(page, seconds=30) == (3, 24)
    assert page.waits >= 1


def test_wait_sticker_thumbs_timeout_returns_last_sample():
    panel = _FakePanel([[0, 24]])
    page = _ThumbPage()
    with patch.object(client, "_sticker_panel", return_value=panel):
        assert client._wait_sticker_thumbs(page, seconds=0) == (0, 24)
    assert page.waits == 0


# ------------------------------------------------------ 失败 detail 取证契约
def test_send_sticker_failure_detail_carries_thumb_stats():
    """失败 detail 必须带面板缩略图统计——2026-12-11 事故的定性抓手。"""
    clock = {"t": 1000.0}

    class _FakeTime:
        @staticmethod
        def time():
            return clock["t"]

    class _Box:
        def evaluate(self, js, arg=None):
            return True

        def focus(self, timeout=None):
            return True

    class _Page:
        def wait_for_timeout(self, ms):
            clock["t"] += ms / 1000.0

        def evaluate(self, js, arg=None):
            if arg is not None:  # _LOCATE_STICKER_JS：定位+打标（不点击）
                return {"located": True, "how": "exact", "total": 24, "avail": []}
            if js == client._SYN_STICKER_CLICK_JS:  # v32 合成点击
                return "dispatched"
            return "DIV | | fake | "  # 失败现场 activeElement 取证

    with ExitStack() as stack:
        stack.enter_context(patch.object(client, "time", _FakeTime))
        stack.enter_context(
            patch.object(client, "find_conversation",
                         lambda page, name: (object(), name)))
        stack.enter_context(patch.object(client, "_open_chat", lambda *a: True))
        stack.enter_context(
            patch.object(client, "_chat_title", lambda page: "丶许诺"))
        stack.enter_context(patch.object(client, "_find_input", lambda page: _Box()))
        stack.enter_context(
            patch.object(client, "_bubbles", lambda page, limit=12: []))
        stack.enter_context(
            patch.object(client, "_open_sticker_panel", lambda page: True))
        stack.enter_context(
            patch.object(client, "_wait_sticker_thumbs", lambda page: (0, 24)))
        stack.enter_context(
            patch.object(client, "_sticker_thumbs", lambda page: (0, 24)))
        stack.enter_context(patch.object(client, "_debug_shot", lambda *a: None))
        stack.enter_context(
            patch.object(client, "_restore_composer", lambda page: None))
        ok, evidence, detail = client.send_sticker(_Page(), "丶许诺", "续火花")

    assert not ok
    assert evidence == "none"
    assert "30 秒内未见气泡回显" in detail
    assert "面板缩略图 0/24 已加载" in detail


# ------------------------------- 聚焦 + 合成点击（2026-12-11 探针 v32 定案）
def _run_send_sticker(events, *, click_exc=None, bubbles=None, top_new=False):
    """打桩跑 send_sticker 成功/点击失败路径，记录 focus/syn-click 事件顺序。

    events: 列表，按发生顺序追加 "focus" / "syn-click"。
    click_exc: 非 None 时合成点击（page.evaluate）抛该异常（测失败分支）。
    bubbles: _bubbles 按调用次序返回的序列；默认第 1 次空（基线）、
             之后返回稳定干净气泡（两次采样即判成功）。
    top_new: _top_new_from_me_img 恒定返回值（顶部换新判据，默认关）。
    """
    clock = {"t": 1000.0}

    class _FakeTime:
        @staticmethod
        def time():
            return clock["t"]

    hit = {"fromMe": True, "imgs": 1, "pending": False, "failed": False,
           "text": "", "src": ""}
    calls = {"bubbles": 0}

    def fake_bubbles(page, limit=20):
        calls["bubbles"] += 1
        if bubbles is not None:
            i = min(calls["bubbles"] - 1, len(bubbles) - 1)
            return bubbles[i]
        return [] if calls["bubbles"] <= 1 else [hit]

    class _Box:
        def evaluate(self, js, arg=None):
            return True

        def focus(self, timeout=None):
            events.append("focus")
            return True

    class _Page:
        def wait_for_timeout(self, ms):
            clock["t"] += ms / 1000.0

        def evaluate(self, js, arg=None):
            if arg is not None:  # _LOCATE_STICKER_JS：定位+打标（不点击）
                return {"located": True, "how": "exact", "total": 24, "avail": []}
            if js == client._SYN_STICKER_CLICK_JS:  # v32 合成点击（无 locator）
                events.append("syn-click")
                if click_exc is not None:
                    raise click_exc
                return "dispatched"
            return "DIV | | fake | "

    with ExitStack() as stack:
        stack.enter_context(patch.object(client, "time", _FakeTime))
        stack.enter_context(
            patch.object(client, "find_conversation",
                         lambda page, name: (object(), name)))
        stack.enter_context(patch.object(client, "_open_chat", lambda *a: True))
        stack.enter_context(
            patch.object(client, "_chat_title", lambda page: "丶许诺"))
        stack.enter_context(patch.object(client, "_find_input", lambda page: _Box()))
        stack.enter_context(patch.object(client, "_bubbles", fake_bubbles))
        stack.enter_context(
            patch.object(client, "_top_new_from_me_img", lambda page: top_new))
        stack.enter_context(
            patch.object(client, "_open_sticker_panel", lambda page: True))
        stack.enter_context(
            patch.object(client, "_wait_sticker_thumbs", lambda page: (24, 24)))
        stack.enter_context(
            patch.object(client, "_sticker_thumbs", lambda page: (24, 24)))
        stack.enter_context(patch.object(client, "_debug_shot", lambda *a: None))
        stack.enter_context(
            patch.object(client, "_restore_composer", lambda page: None))
        return client.send_sticker(_Page(), "丶许诺", "续火花")


def test_send_sticker_focuses_before_click():
    """先聚焦输入框、再对打标元素做合成派发——顺序不能反。

    探针对照（2026-12-11 v32 定案）：处理器在表情项子元素 imgBox 且不查
    isTrusted，合成 pointer/mouse 全序列即可发送（D1 实锤）；晚间 CDP
    可信输入通道会死，故点击必须走合成派发而非 locator 可信点击。
    保留聚焦：DOM 回车兜底（_DOM_ENTER_JS）需要编辑器持焦。
    """
    events = []
    ok, evidence, detail = _run_send_sticker(events)
    assert ok, detail
    assert evidence == "page_echo"
    assert events.index("focus") < events.index("syn-click")
    assert "locator" not in "".join(events)  # 不再依赖 locator 可信点击


def test_send_sticker_click_failure_returns_detail():
    """定位、聚焦都成功但合成点击失败：如实报点击失败，别混成定位问题。"""
    events = []
    ok, evidence, detail = _run_send_sticker(
        events, click_exc=RuntimeError("boom"))
    assert not ok
    assert evidence == "none"
    assert "RuntimeError" in detail
    assert "聚焦" in detail
    assert "syn-click" in events  # 确实走到了点击这一步


# ------------------- 顶部换新判据（2026-12-17 no-echo 三连诊）
def test_send_sticker_top_change_detects_when_count_flat():
    """计数漏判兜底：列表封顶时新贴纸挤进 0 号位、最旧同款挤出窗口，
    含图气泡数原地踏步——顶部元素换新且是自己发的含图气泡必须判成功。

    生产实锤（2026-12-17）：丶许诺/胡育东/刘垒三例 16 秒 no-echo，
    截图里贴纸早已发出，计数式回读（len(hits) > before）始终不成立。
    """
    flame = {"fromMe": True, "imgs": 1, "pending": False, "failed": False,
             "text": "", "src": ""}
    events = []
    ok, evidence, detail = _run_send_sticker(
        events, bubbles=[[flame, flame]], top_new=True)
    assert ok, detail
    assert evidence == "page_echo"


def test_send_sticker_top_change_requires_hits():
    """顶部换新但读不到含图气泡时不能判成功——对方来消息把顶部换掉
    就误报「已发送」比漏报更糟，宁可保守。"""
    events = []
    ok, evidence, detail = _run_send_sticker(
        events, bubbles=[[]], top_new=True)
    assert not ok
    assert evidence == "none"
    assert "30 秒内未见气泡回显" in detail


def test_top_new_js_checks_identity_fromme_imgs():
    """顶部换新判据 JS 合同：元素身份比对 + isFromMe + img 计数。

    不能退化成文本比对——续火花好友顶部消息同款同文，文本比对恒相等；
    也不能只看身份——对方来消息同样换顶部，必须 fromMe+含图双闸。
    """
    js = client._TOP_NEW_JS
    assert "__spkBaseTop" in js
    assert "isFromMe" in js
    assert "querySelectorAll('img')" in js
    assert "window.__spkBaseTop" in client._TOP_MARK_JS
