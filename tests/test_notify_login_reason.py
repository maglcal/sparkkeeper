"""task.failed 通知必须带登录态原因（2026-12-23 盲区修复）。

背景：账号失效当天 Bark 推的只有「本轮发送失败 9 个目标」——不区分
登录态失效 / 昵称写错 / 网络问题，用户收到通知也不知道该去重新扫码。
失败明细（outcome.errors）里含「登录」的都是登录态类失败：
未登录（douyin_worker）/ 登录态不可用（need_login）/ 登录态疑似降级。
"""
from __future__ import annotations

from unittest.mock import patch

from core.models import SendResult
from core.scheduler import Scheduler


def _cfg(targets=("t1", "t2")):
    return {
        "timezone": "Asia/Shanghai",
        "dispatch": {
            "enabled": True,
            "dailyTime": "09:00",
            "jitter": {"accountStartMinSeconds": 0, "accountStartMaxSeconds": 0,
                       "targetMinSeconds": 0, "targetMaxSeconds": 0},
            "shuffleTargets": False,
            "maxAttemptsPerDay": 3,
            "retryGapMinutes": 20,
        },
        "patrol": {"enabled": False},
        "notifications": {"enabled": True, "events": ["task.failed"]},
        "accounts": [{"id": "acc", "label": "主号", "worker": "fake",
                      "targets": list(targets)}],
        "targets": [{"id": t, "label": t, "enabled": True} for t in targets],
    }


class _Store:
    def claim(self, *a, **kw):
        return True

    def get(self, *a, **kw):
        return None

    def finish(self, *a, **kw):
        return True


class _Locks:
    def acquire(self, *a, **kw):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield True

        return _cm()


class _Registry:
    """按 target_id 返回不同失败原因的假 registry。"""

    def __init__(self, reasons: dict[str, str]):
        self.reasons = reasons

    def get(self, _name):
        reasons = self.reasons

        class _W:
            def send(self, _acc, target):
                if reasons.get(target.id) == "__ok__":
                    return SendResult(True, "page_echo", "已发送")
                return SendResult(False, "none", reasons.get(target.id, "失败"))

        return _W()

    def failure(self, msg):
        return SendResult(False, "none", msg)


def _run(reasons: dict[str, str], targets=("t1", "t2")):
    cfg = _cfg(targets)
    sched = Scheduler(cfg, registry=_Registry(reasons),
                      store=_Store(), locks=_Locks())
    sched.daily_time_reached = lambda: True
    with patch("core.scheduler.notify") as notify:
        sched.run(force=True)
    return notify


def _texts(notify) -> list[str]:
    """取出所有 task.failed 调用的正文（notify(config, event, text)）。"""
    return [
        c.args[2] for c in notify.call_args_list
        if len(c.args) >= 3 and c.args[1] == "task.failed"
    ]


def test_login_failure_reason_appended():
    """登录态类失败：通知必须点名原因 + 给出动作（重新扫码）。"""
    notify = _run({"t1": "登录态不可用：页面提示「请登录」",
                   "t2": "登录态疑似降级：会话列表只读到 4 项，请重新扫码登录"})
    texts = _texts(notify)
    assert len(texts) == 1, texts
    text = texts[0]
    assert "本轮发送失败 2 个目标" in text
    assert "其中 2 个是登录态失效" in text
    assert "重新扫码登录" in text, "通知必须告诉用户该做什么"


def test_non_login_failure_keeps_plain_text():
    """非登录类失败（如昵称找不到）：不许硬塞登录态原因（误导）。"""
    notify = _run({"t1": "会话列表里找不到昵称完全匹配「好友」的会话",
                   "t2": "点击会话后聊天窗没有打开"})
    texts = _texts(notify)
    assert len(texts) == 1, texts
    assert texts[0] == "本轮发送失败 2 个目标"
    assert "登录" not in texts[0]


def test_mixed_failures_count_login_only():
    """混合失败：只数登录态的那部分，总数照报。"""
    notify = _run({"t1": "该账号还没有登录，请先在控制台扫码登录",
                   "t2": "输入框内容与预期不一致，已放弃发送"})
    texts = _texts(notify)
    assert len(texts) == 1, texts
    text = texts[0]
    assert "本轮发送失败 2 个目标" in text
    assert "其中 1 个是登录态失效" in text


def test_all_success_no_failed_notification():
    """全成功：不许发 task.failed。"""
    notify = _run({"t1": "__ok__", "t2": "__ok__"})
    assert not any(
        len(c.args) >= 2 and c.args[1] == "task.failed"
        for c in notify.call_args_list
    ), "成功轮次不该发 task.failed"
