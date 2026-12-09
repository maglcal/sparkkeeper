"""总览四块统计的刷新链路。

2026-12-05 反馈：①改了定时时间，总览的「定时器」要手动 F5 才变；②在账号管理页
刷新火花后，总览的「最长火花」不出现，只有在火花状态页刷新才显示。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from webui.app import _streak_jobs, app, douyin_streaks_last

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "app" / "webui" / "static" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app" / "webui" / "static" / "index.html").read_text(encoding="utf-8")


class _FakeClient:
    host = "127.0.0.1"


class _FakeRequest:
    method = "GET"
    headers = {"authorization": "Bearer overview-test"}


@pytest.fixture(autouse=True)
def auth_env(monkeypatch):
    monkeypatch.setenv("SPARKFLOW_UI_TOKEN", "overview-test")
    monkeypatch.delenv("SPARKFLOW_GATEWAY_MODE", raising=False)


def _save_body() -> str:
    m = re.search(r"async function saveAllSettings\(.*?\n\}", JS, re.S)
    assert m, "找不到 saveAllSettings"
    return m.group(0)


def test_save_settings_refreshes_overview_immediately():
    body = _save_body()
    assert "loadSchedulerStatus()" in body, "保存后要立刻刷新总览定时器，不能等 30 秒轮询"
    assert "loadStatus()" in body, "保存后要刷新总览的账号数 / 续火花对象数"


def test_streak_busy_and_error_show_in_overview():
    assert "d.textContent = '读取中'" in JS, "抓取中总览要有反馈，否则在账号页点刷新看不到任何动静"
    assert "'账号未登录，先扫码登录'" in JS, "抓取失败要在总览说明原因"


def test_switch_to_overview_repaints_cached_streak():
    assert "new CustomEvent('view:change'" in HTML, "切页要通知外部脚本"
    assert "addEventListener('view:change'" in JS
    assert "updateOverviewStreak(state.streakRows)" in JS


def test_last_streak_restored_after_reload():
    assert "loadLastStreaks" in JS
    assert "loadStatus().then(() => { loadSettings(); loadLastStreaks(); });" in JS, (
        "F5 后要恢复最近一次抓取结果，否则总览又变回「点刷新读取」"
    )


def test_last_endpoint_returns_newest_done_job():
    _streak_jobs.clear()
    try:
        _streak_jobs["old"] = {
            "accountId": "a1", "status": "done", "finishedAt": 1,
            "conversations": [{"name": "旧结果", "days": 5, "lit": True}],
        }
        _streak_jobs["new"] = {
            "accountId": "a1", "status": "done", "finishedAt": 9,
            "conversations": [{"name": "新结果", "days": 30, "lit": True}],
        }
        _streak_jobs["running"] = {"accountId": "a1", "status": "running", "finishedAt": 99}
        r = douyin_streaks_last(_FakeRequest())
        assert r["found"] is True
        assert r["accountId"] == "a1"
        assert r["conversations"][0]["name"] == "新结果", "要取最近一次成功的结果，不是最后一次任务"
    finally:
        _streak_jobs.clear()


def test_last_endpoint_ignores_failed_jobs():
    _streak_jobs.clear()
    try:
        _streak_jobs["bad"] = {"status": "error", "finishedAt": 5, "conversations": None}
        assert douyin_streaks_last(_FakeRequest()) == {"found": False}
    finally:
        _streak_jobs.clear()


def test_last_route_registered_before_account_route():
    paths = [getattr(r, "path", "") for r in app.routes]
    assert "/api/douyin/streaks/last" in paths
    assert paths.index("/api/douyin/streaks/last") < paths.index("/api/douyin/streaks/{account_id}"), (
        "静态路由必须排在通配账号路由之前，否则 /last 会被当成 account_id"
    )
