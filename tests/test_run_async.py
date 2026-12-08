"""0.2.0-34 审查尾巴的回归测试：手动执行异步化、失败重试间隔、在途超时接管。

背景（2026-12-05 审查 P2）：
1. /api/run 同步等结果，请求在中间网络层被掐断后前端只看到 Failed to fetch，
   服务端还在跑；用户以为失败再点一次，同一天的目标被重复发送。
2. 定时器一分钟一轮，失败目标的三次机会在三分钟内烧完，之后全天不再尝试。
3. in_flight 若进程中途被杀就永远占着，该目标当天永久跳过。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from core.state import StateStore

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------ 状态库：重试间隔
def _retry_setup(tmp_path: Path) -> StateStore:
    store = StateStore(str(tmp_path / "state.db"))
    assert store.claim("acc", "t1", "2026-12-05", 3) is True
    assert store.finish("acc", "t1", "2026-12-05", 1, "failed", "none", "x") is True
    return store


def test_failed_target_respects_retry_gap(tmp_path):
    store = _retry_setup(tmp_path)
    # 刚失败：默认 20 分钟间隔内不允许再试
    assert store.claim("acc", "t1", "2026-12-05", 3, min_retry_seconds=1200) is False


def test_failed_target_retried_after_gap(tmp_path):
    store = _retry_setup(tmp_path)
    with sqlite3.connect(store.db_path) as c:
        c.execute(
            "UPDATE sends SET updated_at=datetime('now','-30 minutes')"
            " WHERE account_id='acc' AND target_id='t1'"
        )
    assert store.claim("acc", "t1", "2026-12-05", 3, min_retry_seconds=1200) is True


def test_zero_gap_keeps_old_behaviour(tmp_path):
    store = _retry_setup(tmp_path)
    # 显式传 0（如手动强制执行）时不节流
    assert store.claim("acc", "t1", "2026-12-05", 3, min_retry_seconds=0) is True


def test_stale_in_flight_is_taken_over(tmp_path):
    store = _retry_setup(tmp_path)
    with sqlite3.connect(store.db_path) as c:
        c.execute(
            "UPDATE sends SET status='in_flight', updated_at=datetime('now','-45 minutes')"
            " WHERE account_id='acc' AND target_id='t1'"
        )
    # 进程中途死掉留下的 in_flight，超过 30 分钟后允许接管，否则目标当天永久跳过
    assert store.claim("acc", "t1", "2026-12-05", 3, min_retry_seconds=1200) is True


def test_fresh_in_flight_still_blocked(tmp_path):
    store = _retry_setup(tmp_path)
    with sqlite3.connect(store.db_path) as c:
        c.execute("UPDATE sends SET status='in_flight' WHERE account_id='acc' AND target_id='t1'")
    # 正在跑的目标不能被别的进程抢走
    assert store.claim("acc", "t1", "2026-12-05", 3, min_retry_seconds=0) is False


# ------------------------------------------------------------ 接口：/api/run 异步
TOKEN = "test-token-123"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from webui import app as webapp

    cfg = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("SPARKFLOW_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("SPARKFLOW_STATE_FILE", str(tmp_path / "state.db"))
    monkeypatch.setenv("SPARKFLOW_PROFILE_ROOT", str(tmp_path / "douyin"))
    monkeypatch.setenv("SPARKFLOW_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("SPARKFLOW_SECRET_FILE", str(tmp_path / "secrets.json"))
    monkeypatch.setenv("SPARKFLOW_UI_TOKEN", TOKEN)
    webapp._run_jobs.clear()
    webapp._run_cancel_events.clear()
    with TestClient(webapp.app) as c:
        yield c


def test_trigger_returns_job_and_polls_result(client, monkeypatch):
    from webui import app as webapp

    def fake_run_tasks(config, force=False, should_cancel=None):
        time.sleep(0.05)
        return [{"account_id": "acc", "sent": 1, "failed": 0, "uncertain": 0}]

    monkeypatch.setattr(webapp, "run_tasks", fake_run_tasks)
    r = client.post("/api/run?force=true", headers=AUTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "running" and body["reused"] is False
    job_id = body["jobId"]

    for _ in range(100):
        st = client.get(f"/api/run/status/{job_id}", headers=AUTH).json()
        if st["status"] != "running":
            break
        time.sleep(0.02)
    assert st["status"] == "done", st
    assert st["outcomes"][0]["sent"] == 1
    assert "finishedAt" in st


def test_trigger_reuses_running_job(client, monkeypatch):
    from webui import app as webapp

    def slow_run(config, force=False, should_cancel=None):
        time.sleep(0.3)
        return []

    monkeypatch.setattr(webapp, "run_tasks", slow_run)
    first = client.post("/api/run", headers=AUTH).json()
    second = client.post("/api/run", headers=AUTH).json()
    # 并发点击不新起浏览器：第二次复用正在跑的任务
    assert second["jobId"] == first["jobId"] and second["reused"] is True


def test_run_failure_hides_exception_text(client, monkeypatch):
    from webui import app as webapp

    def boom(config, force=False, should_cancel=None):
        raise RuntimeError("C:/secret/path token=abc123")

    monkeypatch.setattr(webapp, "run_tasks", boom)
    job_id = client.post("/api/run", headers=AUTH).json()["jobId"]
    for _ in range(100):
        st = client.get(f"/api/run/status/{job_id}", headers=AUTH).json()
        if st["status"] != "running":
            break
        time.sleep(0.02)
    assert st["status"] == "error"
    assert st["error"] == "RuntimeError"
    # 异常原文只进服务端日志，不能回给浏览器
    assert "secret" not in json.dumps(st, ensure_ascii=False)


def test_unknown_job_is_404(client):
    assert client.get("/api/run/status/nope", headers=AUTH).status_code == 404


def test_trigger_requires_auth(client):
    assert client.post("/api/run").status_code == 401


# ------------------------------------------------------ 手动执行不受重试间隔限制
def _sched_config():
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
        "accounts": [{"id": "acc", "label": "主号", "worker": "noop", "targets": ["t1"]}],
        "targets": [{"id": "t1", "label": "好友", "enabled": True}],
    }


class _SpyStore:
    def __init__(self):
        self.gaps = []

    def claim(self, account_id, target_id, day, max_attempts, min_retry_seconds=0, force=False):
        self.gaps.append(min_retry_seconds)
        self.last_force = force
        return False  # 不真的发，只关心调度传进来的间隔

    def get(self, *a, **kw):
        return None  # claim 失败后调度器会读一次做原因细分；这里没有记录可分


class _SpyLocks:
    def acquire(self, *a, **kw):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield True

        return _cm()


def test_scheduler_passes_gap_for_timed_run_and_zero_for_force():
    from core.scheduler import Scheduler

    store = _SpyStore()
    sched = Scheduler(_sched_config(), store=store, locks=_SpyLocks())
    # 与真实时钟解耦：否则凌晨跑测试时 dailyTime(09:00) 未到，定时分支直接跳过
    sched.daily_time_reached = lambda: True

    sched.run(force=True)
    assert store.gaps == [0], "手动「立即执行」不该被失败间隔挡住"
    assert store.last_force is True, "手动轮必须把 force 透传给 claim，否则当天已发的目标全被去重挡住（0.1.0-5 bug）"

    store.gaps.clear()
    sched.run(force=False)
    assert store.gaps == [20 * 60], "定时调度要按 retryGapMinutes 摊开重试"
    assert store.last_force is False, "定时轮不能带 force，否则一天会重复发"


# ------------------------------------------------------ 0.2.0-36 任务取消与超时
def test_cancel_stops_running_job_and_sets_cancel_event(client, monkeypatch):
    from webui import app as webapp

    gate = threading.Event()

    def blocked(config, force=False, should_cancel=None):
        gate.wait(2)  # 故意不结束：模拟 Playwright 卡住
        return []

    monkeypatch.setattr(webapp, "run_tasks", blocked)
    job_id = client.post("/api/run", headers=AUTH).json()["jobId"]

    r = client.post(f"/api/run/cancel/{job_id}", headers=AUTH)
    assert r.status_code == 200 and r.json()["ok"] is True
    # 前端立刻能拿到终态，不必等 worker 线程退出
    st = client.get(f"/api/run/status/{job_id}", headers=AUTH).json()
    assert st["status"] == "cancelled"
    assert webapp._run_cancel_events[job_id].is_set(), "取消信号要传给 worker"
    gate.set()


def test_status_expires_stale_running_job(client, monkeypatch):
    """worker 真卡死时，轮询到超时也要让前端脱离「执行中…」，并置位取消信号。"""
    from webui import app as webapp

    gate = threading.Event()

    def blocked(config, force=False, should_cancel=None):
        gate.wait(2)
        return []

    monkeypatch.setattr(webapp, "run_tasks", blocked)
    monkeypatch.setattr(webapp, "RUN_JOB_TIMEOUT", 0.05)
    job_id = client.post("/api/run", headers=AUTH).json()["jobId"]
    time.sleep(0.1)
    st = client.get(f"/api/run/status/{job_id}", headers=AUTH).json()
    assert st["status"] == "timeout", st
    assert webapp._run_cancel_events[job_id].is_set()
    gate.set()


def test_worker_result_does_not_overwrite_timeout(client, monkeypatch):
    """超时判定先落 timeout，worker 稍后收尾不能把它改回 done/cancelled。"""
    from webui import app as webapp

    gate = threading.Event()

    def blocked(config, force=False, should_cancel=None):
        gate.wait(2)
        return [{"account_id": "acc", "sent": 1, "failed": 0, "uncertain": 0}]

    monkeypatch.setattr(webapp, "run_tasks", blocked)
    monkeypatch.setattr(webapp, "RUN_JOB_TIMEOUT", 0.05)
    job_id = client.post("/api/run", headers=AUTH).json()["jobId"]
    time.sleep(0.08)
    assert client.get(f"/api/run/status/{job_id}", headers=AUTH).json()["status"] == "timeout"
    gate.set()
    for _ in range(50):
        st = client.get(f"/api/run/status/{job_id}", headers=AUTH).json()
        if st.get("finishedAt"):
            break
        time.sleep(0.02)
    assert st["status"] == "timeout", st


def test_cancel_unknown_job_is_404(client):
    assert client.post("/api/run/cancel/nope", headers=AUTH).status_code == 404


def test_scheduler_honours_should_cancel_between_targets():
    """协作式取消：置位后不再向后续目标 claim，已完成的 outcome 保留。"""
    from core.scheduler import Scheduler

    cfg = _sched_config()
    cfg["dispatch"]["shuffleTargets"] = False
    cfg["accounts"][0]["targets"] = ["t1", "t2", "t3"]
    cfg["targets"] = [{"id": t, "label": t, "enabled": True} for t in ("t1", "t2", "t3")]

    class _Store(_SpyStore):
        def __init__(self):
            super().__init__()
            self.claims = []

        def claim(self, account_id, target_id, day, max_attempts, min_retry_seconds=0, force=False):
            self.claims.append(target_id)
            self.gaps.append(min_retry_seconds)
            return False

    store = _Store()
    cancel = {"on": False}
    sched = Scheduler(cfg, store=store, locks=_SpyLocks())
    sched.run(force=True, should_cancel=lambda: cancel["on"])
    assert store.claims == ["t1", "t2", "t3"], "未取消时三个目标都应尝试"

    store.claims.clear()
    cancel["on"] = True
    sched.run(force=True, should_cancel=lambda: cancel["on"])
    assert store.claims == [], "取消信号已置位时不应再 claim 任何目标"


def test_run_tasks_forwards_should_cancel(monkeypatch):
    """dispatcher 必须把回调透传到 Scheduler.run，否则取消是空转。"""
    import core.dispatcher as dp

    seen = {}

    class _FakeScheduler:
        def __init__(self, config):
            pass

        def run(self, *, force=False, should_cancel=None):
            seen["cb"] = should_cancel
            return []

    monkeypatch.setattr(dp, "Scheduler", _FakeScheduler)
    marker = lambda: True  # noqa: E731
    dp.run_tasks({}, force=True, should_cancel=marker)
    assert seen["cb"] is marker


# ------------------------------------ 空轮次静默 + 跳过原因细分（2026-12-07）
def _seed_final(store, day, tid, status, attempts):
    """预置当天记录：前 attempts-1 次落 failed，最后一次落 status。"""
    for i in range(attempts):
        assert store.claim("acc", tid, day, 3)
        gen = store.get("acc", tid, day)["generation"]
        st = status if i == attempts - 1 else "failed"
        assert store.finish("acc", tid, day, gen, st, "none", "x")


def test_skip_reasons_are_classified(tmp_path):
    """跳过要分清 已完成 / 失败冷却中 / 次数用尽——日志文案靠它说人话。"""
    from core.scheduler import Scheduler
    from utils.timeutil import day_key, get_tz, now_in

    cfg = _sched_config()
    cfg["accounts"][0]["targets"] = ["t1", "t2", "t3"]
    cfg["targets"] = [{"id": t, "label": t, "enabled": True} for t in ("t1", "t2", "t3")]
    day = day_key(now_in(get_tz(cfg["timezone"])))

    store = StateStore(str(tmp_path / "state.db"))
    _seed_final(store, day, "t1", "sent", 1)       # 已完成
    _seed_final(store, day, "t2", "failed", 1)     # 失败 1 次，刚失败在冷却中
    _seed_final(store, day, "t3", "failed", 3)     # 三次用尽

    sched = Scheduler(cfg, store=store, locks=_SpyLocks())
    sched.daily_time_reached = lambda: True
    outcomes = sched.run(force=False)
    o = outcomes[0]
    assert o.skipped == 3
    assert (o.skipped_done, o.skipped_cooling, o.skipped_exhausted) == (1, 1, 1)
    assert o.sent == 0 and o.failed == 0, "三个目标都不该真的发出去"


def test_quiet_round_is_silent_but_force_round_logs(caplog):
    """到点后每分钟一轮：全跳过的空轮次不打「调度完成」，手动执行必须打。"""
    import logging

    from core.scheduler import Scheduler

    cfg = _sched_config()

    class _AllSkip(_SpyStore):
        pass

    sched = Scheduler(cfg, store=_AllSkip(), locks=_SpyLocks())
    sched.daily_time_reached = lambda: True

    with caplog.at_level(logging.INFO, logger="scheduler"):
        sched.run(force=False)
    assert not any(r.getMessage().startswith("调度完成") for r in caplog.records), \
        "空轮次该静默，整天刷「调度完成」是噪音"

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="scheduler"):
        sched.run(force=True)
    assert any(r.getMessage().startswith("调度完成") for r in caplog.records), \
        "手动「立即执行」哪怕全跳过也要给反馈"
