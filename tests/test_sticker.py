"""原生表情发送：消息选择归一与能力存在性的纯函数回归。

send_sticker 本身要真浏览器 + 真抖音页面，不在单测范围；
这里锁住 worker 侧的分发逻辑（payload.sticker > payload.text > 消息池）
以及 client 侧关键入口确实存在，防止后续重构把表情链路弄丢。
"""
from __future__ import annotations

from core.douyin import client
from core.models import Target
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
    # 面板/按钮候选都必须限定在私信浮层内，避免点到页面别处的同名元素
    assert all(s.startswith('[data-e2e="im-dialog"]') for s in client.STICKER_BUTTONS)
    assert all(s.startswith('[data-e2e="im-dialog"]') for s in client.STICKER_PANELS)


def test_locate_sticker_js_is_nontrivial():
    js = client._LOCATE_STICKER_JS
    assert "emojiPanel" in js          # 面板定位
    assert "dispatchEvent" in js       # DOM 事件驱动（Xvfb 里鼠标不可靠）
    assert "fallbackIndex" in js       # 序号兜底
    assert "scrollTop" in js           # 虚拟渲染滚动重找
