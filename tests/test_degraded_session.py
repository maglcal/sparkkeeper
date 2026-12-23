"""登录态降级检测与账号健康可见（2026-12-23 事故后新增）。

背景：旧登录态被抖音服务端降级——会话列表只回 4 项（基线 12）、昵称变成
未解析的 19 位数字 ID，但 detect_login 只看 cookie 名存在，全程绿灯，
以普通「发送失败」爆出，用户完全无感知；删号重登（新 cookie）立即恢复。

锁住三层合同：
① client.find_conversation：会话列表明显偏少/昵称大面积变数字 ID 时，
   失败原因必须改判「登录态疑似降级」——普通"找不到昵称"会误导用户去改
   昵称，真正要做的动作是重新扫码登录；匹配成功路径不受影响；
② client.looks_degraded：判定线与数字 ID 信号的纯函数行为；
③ webui：_run_streak_job 抓取结果标注、/api/settings 返回 streakHealth
   （含降级告警），给前端「上次抓取：N 个会话」供账号区展示。
"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.douyin import client as dclient
from core.douyin import session as dsession

ROOT = Path(__file__).resolve().parents[1]

_NUMERIC_4 = [
    "7345678901234567890",
    "9876543210987654321",
    "1112223334445556667",
    "5556667778889990001",
]
_NORMAL_12 = [f"好友{i:02d}" for i in range(12)]


# ------------------------------------------------- ① find_conversation 改判
class _Row:
    def __init__(self, name: str):
        self._name = name

    def is_visible(self) -> bool:
        return True


class _Rows:
    def __init__(self, names: list[str]):
        self._names = [_Row(n) for n in names]

    def count(self) -> int:
        return len(self._names)

    def nth(self, i: int) -> _Row:
        return self._names[i]


class _Page:
    """最小假 page：locator 返回固定昵称列表，滚动永远到头。"""

    def __init__(self, names: list[str]):
        self._names = names

    def locator(self, _sel):
        return _Rows(self._names)

    def wait_for_timeout(self, _ms):
        pass


def _find(names: list[str], target: str):
    with patch.object(dclient, "_row_name", lambda row: row._name), \
            patch.object(dclient, "_scroll_conversations", lambda *a, **k: False):
        return dclient.find_conversation(_Page(names), target)


def test_few_conversations_reclassify_as_degraded():
    """4 项（降级态基线）找不到人：必须改判「登录态疑似降级」，不是改昵称提示。"""
    row, reason = _find(_NUMERIC_4, "查无此人")
    assert row is None
    assert "登录态疑似降级" in reason
    assert "重新扫码登录" in reason, "改判必须给出真正的动作"
    assert "找不到昵称完全匹配" not in reason


def test_full_list_not_found_keeps_plain_reason():
    """12 项正常列表找不到人：仍是普通「找不到昵称」，不许误报降级。"""
    row, reason = _find(_NORMAL_12, "查无此人")
    assert row is None
    assert "找不到昵称完全匹配" in reason
    assert "降级" not in reason


def test_numeric_id_names_at_full_count_still_degraded():
    """数量够但昵称全是 10+ 位数字 ID（服务端不回资料的形态）：同样算降级。"""
    row, reason = _find([f"7345678901{i:09d}" for i in range(12)], "查无此人")
    assert row is None
    assert "登录态疑似降级" in reason


def test_exact_match_still_works_when_list_is_small():
    """降级只改失败文案，不拦成功路径：目标在列表里照样返回。"""
    row, name = _find(_NUMERIC_4, _NUMERIC_4[2])
    assert row is not None
    assert name == _NUMERIC_4[2]


# ------------------------------------------------------- ② looks_degraded 纯函数
def test_looks_degraded_threshold():
    assert dclient.looks_degraded(_NUMERIC_4) is True          # 4 < 8 判定线
    assert dclient.looks_degraded(_NORMAL_12) is False         # 12 项正常昵称
    assert dclient.looks_degraded([]) is True                  # 空列表也算异常


def test_looks_degraded_numeric_id_signal():
    """数量正常但过半昵称是纯数字 ID → 降级；个别数字名不误伤。"""
    mixed = [f"7345678901{i:09d}" for i in range(6)] + [f"好友{i}" for i in range(6)]
    assert dclient.looks_degraded(mixed) is True
    mostly_normal = _NORMAL_12[:11] + ["1234567890123456789"]
    assert dclient.looks_degraded(mostly_normal) is False


# --------------------------------------------- ③-1 _run_streak_job 抓取标注
def _run_job(job_id: str, names: list[str]) -> dict:
    """打桩跑一次抓取任务，返回写回的任务字典（用后即清，避免污染其他用例）。"""
    import webui.app as webapp

    rows = [
        {"name": n, "streak": SimpleNamespace(days=3, lit=True)}
        for n in names
    ]

    class _Ctx:
        pages = [object()]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    # 任务条目由 /api/douyin/streaks/start 接口创建，_run_streak_job 只负责
    # _job_update 写字段——不先插入条目，更新会静默丢弃（get 返回 None）。
    with webapp._streak_jobs_lock:
        webapp._streak_jobs[job_id] = {
            "accountId": "acc-test",
            "status": "running",
            "startedAt": time.time(),
        }
    try:
        with patch.object(dsession, "open_browser", lambda *a, **k: _Ctx()), \
                patch.object(dclient, "open_im",
                             lambda *a, **k: dclient.LoginState("logged_in", "ok")), \
                patch.object(dclient, "collect_all_conversations",
                             lambda *a, **k: list(rows)):
            webapp._run_streak_job(job_id, "acc-test")
        job = dict(webapp._streak_jobs[job_id])
    finally:
        with webapp._streak_jobs_lock:
            webapp._streak_jobs.pop(job_id, None)
    return job


def test_streak_job_marks_degraded_detail():
    """降级抓取：任务 detail 必须带「疑似降级」提示，不能只报 N 个会话。"""
    job = _run_job("job-deg-case", _NUMERIC_4)
    assert job["status"] == "done"
    assert "降级" in job["detail"]
    assert "重新扫码登录" in job["detail"]
    assert len(job["conversations"]) == 4


def test_streak_job_normal_detail_untouched():
    """正常抓取：detail 保持原文案，不加降级噪音。"""
    job = _run_job("job-normal-case", _NORMAL_12)
    assert job["status"] == "done"
    assert job["detail"] == "读取完成，共 12 个会话"
    assert "降级" not in job["detail"]


# --------------------------------------------- ③-2 /api/settings 健康可见
def _web(monkeypatch, tmp_path):
    """起一个带临时配置的 TestClient（与 test_group_target 同款）。"""
    from fastapi.testclient import TestClient

    from webui.app import app

    cfg = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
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
            yield {"client": c, "headers": {"Authorization": "Bearer tk"}}

    return _open()


def _inject_done_job(job_id: str, account_id: str, names: list[str]):
    import webui.app as webapp

    job = {
        "accountId": account_id,
        "status": "done",
        "finishedAt": time.time(),
        "conversations": [{"name": n, "days": 1, "lit": False} for n in names],
    }
    with webapp._streak_jobs_lock:
        webapp._streak_jobs[job_id] = job


def _pop_job(job_id: str):
    import webui.app as webapp

    with webapp._streak_jobs_lock:
        webapp._streak_jobs.pop(job_id, None)


def test_settings_streak_health_degraded(monkeypatch, tmp_path):
    """降级账号：streakHealth.degraded=true 且 warnings 里有重新扫码告警。"""
    with _web(monkeypatch, tmp_path) as web:
        c, H = web["client"], web["headers"]
        aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
        _inject_done_job("t-deg", aid, _NUMERIC_4)
        try:
            body = c.get(f"/api/settings/{aid}", headers=H).json()
        finally:
            _pop_job("t-deg")
    h = body["streakHealth"]
    assert h["count"] == 4
    assert h["degraded"] is True
    assert any("降级" in w and "重新扫码" in w for w in body["warnings"])


def test_settings_streak_health_normal(monkeypatch, tmp_path):
    """正常账号：degraded=false，不许出现降级告警（误报会训练用户忽略警告）。"""
    with _web(monkeypatch, tmp_path) as web:
        c, H = web["client"], web["headers"]
        aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
        _inject_done_job("t-ok", aid, _NORMAL_12)
        try:
            body = c.get(f"/api/settings/{aid}", headers=H).json()
        finally:
            _pop_job("t-ok")
    h = body["streakHealth"]
    assert h["count"] == 12
    assert h["degraded"] is False
    assert not any("降级" in w for w in body["warnings"])


def test_settings_streak_health_absent_without_job(monkeypatch, tmp_path):
    """没抓过（或任务已过期）：streakHealth 为 null，前端不显示该项。"""
    with _web(monkeypatch, tmp_path) as web:
        c, H = web["client"], web["headers"]
        aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
        body = c.get(f"/api/settings/{aid}", headers=H).json()
    assert body.get("streakHealth") is None
