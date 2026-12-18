"""群聊目标（保活跃，不计火花，2026-12-18 用户澄清需求后新增）。

锁住三层合同：
① client._title_matches：群窗标题可能带成员数后缀，loose 模式双向包含、
   严格模式仍严格（私聊的发错人保护不能被削弱）；
② worker.send：group 目标跳过 before/after 两次火花回读，detail 走群语义；
③ API：payload.group 的保存/读回，旧客户端不带 group 时不留脏字段。
"""
from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from core.douyin import client
from core.models import Account, Target
from core.workers import douyin_worker as DW
from core.workers.douyin_worker import DouyinWorker

ROOT = Path(__file__).resolve().parents[1]


def _cfg(**over):
    base = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    base.update(over)
    return base


# ------------------------------------------------------- ① 标题校验纯函数
def test_title_matches_strict_equal():
    assert client._title_matches("丶许诺", "丶许诺") is True
    assert client._title_matches("别人", "丶许诺") is False


def test_title_matches_empty_title_skips():
    """取不到标题不拦发送（_chat_title 合同：失去保护但不挡路）。"""
    assert client._title_matches("", "丶许诺") is True


def test_title_matches_loose_allows_member_count_suffix():
    """群窗标题带成员数后缀：loose 放行，严格仍拦。"""
    title = "技术来了三群 (42)"
    assert client._title_matches(title, "技术来了三群", loose=True) is True
    assert client._title_matches(title, "技术来了三群", loose=False) is False


def test_title_matches_loose_still_blocks_wrong_chat():
    """loose 不是放行一切：完全不相干的标题照样拦（发错群比不发更糟）。"""
    assert client._title_matches("领克交流群", "技术来了三群", loose=True) is False


# ------------------------------------------------------- ② worker 群分支
def _run_worker_send(payload: dict, *, send_ret=(True, "page_echo", "已发送给 X，页面已回显")):
    """打桩跑 DouyinWorker.send，返回 (result, read_streak 调用次数)。"""
    streak_calls = {"n": 0}

    def fake_read_streak(page, name):
        streak_calls["n"] += 1
        return None

    class _Ctx:
        pages = [object()]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    with ExitStack() as stack:
        stack.enter_context(patch.object(DW, "open_browser", lambda *a, **k: _Ctx()))
        stack.enter_context(patch.object(DW, "profile_ready", lambda *a, **k: True))
        stack.enter_context(
            patch.object(client, "open_im",
                         lambda *a, **k: client.LoginState("logged_in", "ok")))
        stack.enter_context(
            patch.object(client, "read_streak", fake_read_streak))
        stack.enter_context(
            patch.object(client, "send_message",
                         lambda *a, **k: send_ret))
        stack.enter_context(
            patch.object(client, "send_sticker",
                         lambda *a, **k: (True, "page_echo", "表情已发送")))
        worker = DW.DouyinWorker(options={})
        result = worker.send(
            Account(id="acc", label="acc", worker="douyin"),
            Target(id="dy-t", label="群", payload=payload),
        )
    return result, streak_calls["n"]


def test_group_target_skips_streak_readback():
    """群不计火花：before/after 两次回读都不该发生（省两轮列表滚动）。"""
    result, calls = _run_worker_send(
        {"friend": "技术来了三群", "group": True, "text": "打卡"})
    assert result.ok, result.detail
    assert calls == 0, "群目标不应调用 read_streak"
    assert "群聊目标" in result.detail
    assert "火花" not in result.detail.replace("不计火花", ""), "不该出现火花状态文案"


def test_group_target_loose_title_passed():
    """群目标必须以 loose_title 调发送（否则群窗标题后缀会拦死发送）。"""
    seen = {}

    def fake_send(page, friend, text, **kw):
        seen.update(kw)
        return True, "page_echo", "ok"

    class _Ctx:
        pages = [object()]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    with ExitStack() as stack:
        stack.enter_context(patch.object(DW, "open_browser", lambda *a, **k: _Ctx()))
        stack.enter_context(patch.object(DW, "profile_ready", lambda *a, **k: True))
        stack.enter_context(
            patch.object(client, "open_im",
                         lambda *a, **k: client.LoginState("logged_in", "ok")))
        stack.enter_context(patch.object(client, "read_streak",
                                         lambda *a, **k: None))
        stack.enter_context(patch.object(client, "send_message", fake_send))
        DW.DouyinWorker(options={}).send(
            Account(id="acc", label="acc", worker="douyin"),
            Target(id="dy-t", label="群",
                   payload={"friend": "技术来了三群", "group": True}))
    assert seen.get("loose_title") is True


def test_private_target_still_reads_streak():
    """私聊目标行为不变：照旧回读火花（群改动不能削弱私聊链路）。"""
    result, calls = _run_worker_send({"friend": "丶许诺", "text": "在"})
    assert result.ok, result.detail
    assert calls == 2, "私聊目标应有 before/after 两次回读"


# ------------------------------------------------------- ③ API 读写
def _web(monkeypatch, tmp_path):
    """起一个带临时配置的 TestClient；用 with 打开。"""
    from contextlib import contextmanager

    from fastapi.testclient import TestClient

    from webui.app import app

    cfg = _cfg()
    p = tmp_path / "config.json"
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("SPARKFLOW_CONFIG_FILE", str(p))
    monkeypatch.setenv("SPARKFLOW_STATE_FILE", str(tmp_path / "state.db"))
    monkeypatch.setenv("SPARKFLOW_PROFILE_ROOT", str(tmp_path / "douyin"))
    monkeypatch.setenv("SPARKFLOW_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("SPARKFLOW_SECRET_FILE", str(tmp_path / "secrets.json"))
    monkeypatch.setenv("SPARKFLOW_UI_TOKEN", "tk")

    @contextmanager
    def _open():
        with TestClient(app) as c:
            yield {
                "client": c,
                "headers": {"Authorization": "Bearer tk"},
                "config": p,
            }

    return _open()


def test_settings_group_flag_roundtrip(monkeypatch, tmp_path):
    with _web(monkeypatch, tmp_path) as web:
        c, H = web["client"], web["headers"]
        aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]

        body = {"enabled": True, "dailyTime": "09:00", "defaultText": "在",
                "targets": [{"friend": "技术来了三群", "text": "", "group": True},
                            {"friend": "丶许诺", "text": "在"}]}
        r = c.post(f"/api/settings/{aid}", headers=H, json=body)
        assert r.status_code == 200, r.text

        cfg = json.loads(web["config"].read_text(encoding="utf-8"))
        by_friend = {t["payload"]["friend"]: t["payload"] for t in cfg["targets"]}
        assert by_friend["技术来了三群"].get("group") is True
        assert "group" not in by_friend["丶许诺"], "非群目标不带 group 脏字段"

        got = c.get(f"/api/settings/{aid}", headers=H).json()
        by_friend = {t["friend"]: t for t in got["targets"]}
        assert by_friend["技术来了三群"]["group"] is True
        assert by_friend["丶许诺"]["group"] is False


def test_settings_group_flag_can_be_cleared(monkeypatch, tmp_path):
    with _web(monkeypatch, tmp_path) as web:
        c, H = web["client"], web["headers"]
        aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]

        body = {"enabled": True, "dailyTime": "09:00", "defaultText": "在",
                "targets": [{"friend": "技术来了三群", "text": "", "group": True}]}
        c.post(f"/api/settings/{aid}", headers=H, json=body)
        body["targets"][0]["group"] = False
        c.post(f"/api/settings/{aid}", headers=H, json=body)

        cfg = json.loads(web["config"].read_text(encoding="utf-8"))
        assert "group" not in cfg["targets"][0]["payload"]
