"""随机窗口 + 内容按天随机（2026-12-18 两项风控调整）的回归。

锁住四层合同：
① timeutil 窗口原语：成对校验、窗口起始时刻（含跨零点）、时长（起=止退化）；
② config._migrate 窗口成对规范化：坏配置成对删除退回 dailyTime 单点；
③ daily_draw 抽签持久化：同键不重抽（重启不换时刻）、跨窗口换键重抽；
④ worker 内容选择：同 target 同天内容稳定（重试一致）、跨天换一条；
   设置接口窗口/消息池的保存读回与旧客户端兼容。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.config import _migrate
from core.daily_draw import account_moment
from core.models import Target
from core.workers.douyin_worker import DouyinWorker
from utils.timeutil import (
    valid_daily_time,
    window_config,
    window_duration_minutes,
    window_instance_start,
)

CST = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parents[1]


def _cfg(**over):
    base = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    base.update(over)
    return base


# ------------------------------------------------------------ ① timeutil 原语
@pytest.mark.parametrize(
    "value,ok",
    [
        ("09:00", True), ("0:05", True), ("23:59", True), (" 08:30 ", True),
        ("24:00", False), ("9:60", False), ("abc", False), ("", False),
        (None, False), ("0900", False),
    ],
)
def test_valid_daily_time_strict(value, ok):
    assert valid_daily_time(value) is ok


def test_window_config_requires_valid_pair():
    assert window_config({"windowStart": "08:00", "windowEnd": "09:30"}) == ("08:00", "09:30")
    # 半截/坏值一律 None（运行期防御，_migrate 已挡一道）
    assert window_config({"windowStart": "08:00"}) is None
    assert window_config({"windowStart": "08:00", "windowEnd": "bad"}) is None
    assert window_config({}) is None
    assert window_config(None) is None


def test_window_instance_start_same_day():
    now = datetime(2026, 12, 18, 10, 0, tzinfo=CST)
    assert window_instance_start(now, "08:00", "09:30") == datetime(
        2026, 12, 18, 8, 0, tzinfo=CST)


def test_window_instance_start_equal_is_single_point():
    now = datetime(2026, 12, 18, 23, 0, tzinfo=CST)
    assert window_instance_start(now, "09:00", "09:00") == datetime(
        2026, 12, 18, 9, 0, tzinfo=CST)


def test_window_instance_start_cross_midnight():
    """跨零点：凌晨属于昨天开的那个窗口；傍晚还没开窗，等今天晚上。"""
    # 01:00（22:00-06:00 窗口内）→ 昨天 22:00 开的窗
    early = datetime(2026, 12, 18, 1, 0, tzinfo=CST)
    assert window_instance_start(early, "22:00", "06:00") == datetime(
        2026, 12, 17, 22, 0, tzinfo=CST)
    # 20:00（还没到 22:00）→ 今天 22:00 才开
    late = datetime(2026, 12, 18, 20, 0, tzinfo=CST)
    assert window_instance_start(late, "22:00", "06:00") == datetime(
        2026, 12, 18, 22, 0, tzinfo=CST)


def test_window_duration_minutes():
    assert window_duration_minutes("09:00", "09:00") == 0      # 起=止 → 单点
    assert window_duration_minutes("09:00", "09:30") == 30
    assert window_duration_minutes("22:00", "06:00") == 8 * 60  # 跨零点
    assert window_duration_minutes("09:30", "09:00") == 23 * 60 + 30


# ------------------------------------------------------------ ② _migrate 成对规范化
def test_migrate_keeps_valid_window_pair():
    cfg = _cfg()
    cfg["dispatch"]["windowStart"] = "08:00"
    cfg["dispatch"]["windowEnd"] = "09:30"
    _migrate(cfg)
    assert cfg["dispatch"]["windowStart"] == "08:00"
    assert cfg["dispatch"]["windowEnd"] == "09:30"


def test_migrate_drops_half_or_bad_window():
    # 只有 start → 成对删
    cfg = _cfg()
    cfg["dispatch"]["windowStart"] = "08:00"
    _migrate(cfg)
    assert "windowStart" not in cfg["dispatch"]
    assert "windowEnd" not in cfg["dispatch"]
    # 一个合法一个坏 → 也成对删
    cfg = _cfg()
    cfg["dispatch"]["windowStart"] = "08:00"
    cfg["dispatch"]["windowEnd"] = "25:99"
    _migrate(cfg)
    assert "windowStart" not in cfg["dispatch"]
    assert "windowEnd" not in cfg["dispatch"]


# ------------------------------------------------------------ ③ 抽签持久化
@pytest.fixture()
def draw_file(monkeypatch, tmp_path):
    p = tmp_path / "daily-draw.json"
    monkeypatch.setenv("SPARKFLOW_DRAW_FILE", str(p))
    return p


def test_account_moment_same_key_not_redrawn(draw_file):
    """同窗口同账号第二次调用必须返回已抽的值——重启不重抽。"""
    inst = datetime(2026, 12, 18, 8, 0, tzinfo=CST)
    now = datetime(2026, 12, 18, 8, 0, tzinfo=CST)
    m1 = account_moment("acc", inst, 120, now)
    m2 = account_moment("acc", inst, 120, now)  # 模拟下一分钟的定时器
    assert m1 == m2
    assert draw_file.exists(), "抽签必须落盘，否则重启换时刻"
    data = json.loads(draw_file.read_text(encoding="utf-8"))
    assert "2026-12-18|acc" in data


def test_account_moment_moment_inside_window(draw_file):
    inst = datetime(2026, 12, 18, 8, 0, tzinfo=CST)
    now = datetime(2026, 12, 18, 8, 0, tzinfo=CST)
    m = account_moment("acc", inst, 120, now)
    assert inst <= m <= inst + timedelta(minutes=120)


def test_account_moment_zero_duration_is_window_start(draw_file):
    """窗口起=止（单点退化）：时刻恒为窗口起点，不浪费随机。"""
    inst = datetime(2026, 12, 18, 9, 0, tzinfo=CST)
    now = datetime(2026, 12, 18, 9, 0, tzinfo=CST)
    assert account_moment("acc", inst, 0, now) == inst


def test_account_moment_new_window_redraws(draw_file):
    """换窗口（instance_start 变）→ 新键 → 重新抽签。"""
    d1 = datetime(2026, 12, 18, 8, 0, tzinfo=CST)
    now = datetime(2026, 12, 18, 8, 0, tzinfo=CST)
    account_moment("acc", d1, 60, now)
    d2 = datetime(2026, 12, 19, 8, 0, tzinfo=CST)
    data = json.loads(draw_file.read_text(encoding="utf-8"))
    assert "2026-12-19|acc" not in data
    account_moment("acc", d2, 60, now)
    data = json.loads(draw_file.read_text(encoding="utf-8"))
    assert "2026-12-19|acc" in data


def test_account_moment_prunes_old_keys(draw_file):
    """抽签文件只留 3 天内的键，不会无限涨。"""
    old_inst = datetime(2026, 12, 10, 8, 0, tzinfo=CST)
    now = datetime(2026, 12, 18, 8, 0, tzinfo=CST)
    account_moment("acc", old_inst, 60, now)
    account_moment("acc", datetime(2026, 12, 18, 8, 0, tzinfo=CST), 60, now)
    data = json.loads(draw_file.read_text(encoding="utf-8"))
    assert all(k.split("|", 1)[0] >= "2026-12-15" for k in data)


# ------------------------------------------------------------ ④ 内容按天随机
def _t(tid: str) -> Target:
    return Target(id=tid, label="x", payload={"friend": "x"})


def test_pick_message_stable_within_same_day():
    """同 target 同天多次选择必须一致——失败重试不换内容，回读比对才成立。"""
    w = DouyinWorker(options={"messages": ["早", "在吗", "打卡"]})
    w._today = lambda: "2026-12-18"
    picks = {w._pick_message(_t("dy-1"))["text"] for _ in range(10)}
    assert len(picks) == 1, f"同一天必须稳定选同一条，实际 {picks}"


def test_pick_message_changes_across_days():
    """跨天必须换种子（不同日期大概率选不同条）——连续 14 天里至少变过一次。"""
    w = DouyinWorker(options={"messages": ["A", "B", "C", "D", "E", "F"]})
    days = [f"2026-01-{d:02d}" for d in range(1, 15)]
    picks = set()
    for d in days:
        w._today = (lambda dd: lambda: dd)(d)
        picks.add(w._pick_message(_t("dy-1"))["text"])
    assert len(picks) > 1, "14 天全是同一条，说明种子没进日期"


def test_pick_message_per_target_seed():
    """不同 target 同一天可以选不同条（种子含 target.id）。"""
    w = DouyinWorker(options={"messages": ["A", "B", "C", "D", "E", "F"]})
    w._today = lambda: "2026-12-18"
    picks = {w._pick_message(_t(f"dy-{i}"))["text"] for i in range(20)}
    assert len(picks) > 1, "20 个 target 全选同一条，种子没进 target.id"


def test_pick_message_single_entry_short_circuits():
    w = DouyinWorker(options={"messages": ["唯一"]})
    w._today = lambda: "2026-12-18"
    assert w._pick_message(_t("dy-1")) == {"type": "text", "text": "唯一"}


# ------------------------------------------------------------ 设置接口
@pytest.fixture()
def web(monkeypatch, tmp_path):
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
    with TestClient(app) as c:
        yield {
            "client": c,
            "headers": {"Authorization": "Bearer tk"},
            "config": p,
            "tmp": tmp_path,
        }


def test_settings_save_and_read_window(web):
    c, H = web["client"], web["headers"]
    aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
    body = {"enabled": True, "dailyTime": "09:00", "windowStart": "08:00",
            "windowEnd": "09:30", "defaultText": "在", "targets": []}
    r = c.post(f"/api/settings/{aid}", headers=H, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["schedule"]["windowStart"] == "08:00"
    assert r.json()["schedule"]["windowEnd"] == "09:30"

    got = c.get(f"/api/settings/{aid}", headers=H).json()
    assert got["schedule"]["windowStart"] == "08:00"
    assert got["schedule"]["windowEnd"] == "09:30"


def test_settings_bad_window_falls_back_to_single(web):
    """坏窗口不能落盘，回显也必须是空（回显=实际生效值）。"""
    c, H = web["client"], web["headers"]
    aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
    body = {"enabled": True, "dailyTime": "09:00", "windowStart": "08:00",
            "windowEnd": "bad", "defaultText": "在", "targets": []}
    r = c.post(f"/api/settings/{aid}", headers=H, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["schedule"]["windowStart"] == ""
    assert r.json()["schedule"]["windowEnd"] == ""

    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    assert "windowStart" not in cfg["dispatch"]
    assert cfg["dispatch"]["dailyTime"] == "09:00"


def test_settings_clear_window(web):
    """留空窗口字段 → 退回单点模式（清掉已存的窗口）。"""
    c, H = web["client"], web["headers"]
    aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
    body = {"enabled": True, "dailyTime": "09:00", "windowStart": "08:00",
            "windowEnd": "09:30", "defaultText": "在", "targets": []}
    c.post(f"/api/settings/{aid}", headers=H, json=body)
    body["windowStart"] = ""
    body["windowEnd"] = ""
    c.post(f"/api/settings/{aid}", headers=H, json=body)
    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    assert "windowStart" not in cfg["dispatch"]


def test_settings_messages_pool_roundtrip(web):
    """消息池整份提交：文字/表情混排保存→读回原样。"""
    c, H = web["client"], web["headers"]
    aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
    body = {
        "enabled": True, "dailyTime": "09:00", "defaultText": "在",
        "messages": ["早", "在吗", {"type": "sticker", "name": "比心"}],
        "targets": [],
    }
    r = c.post(f"/api/settings/{aid}", headers=H, json=body)
    assert r.status_code == 200, r.text

    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    assert cfg["workers"]["douyin"]["messages"] == [
        "早", "在吗", {"type": "sticker", "name": "比心"}]

    got = c.get(f"/api/settings/{aid}", headers=H).json()
    assert got["pool"] == [
        {"type": "text", "text": "早"},
        {"type": "text", "text": "在吗"},
        {"type": "sticker", "name": "比心"},
    ]


def test_settings_empty_pool_falls_back_to_default(web):
    """池子删空 → 回退默认文字，不留空池（空池运行时发不出内容）。"""
    c, H = web["client"], web["headers"]
    aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
    body = {"enabled": True, "dailyTime": "09:00", "defaultText": "打卡",
            "messages": ["", "  "], "targets": []}
    r = c.post(f"/api/settings/{aid}", headers=H, json=body)
    assert r.status_code == 200, r.text
    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    assert cfg["workers"]["douyin"]["messages"] == ["打卡"]


def test_settings_without_messages_keeps_legacy_branch(web):
    """旧客户端 body 不带 messages 字段：默认文字放池首、手工 dict 条目保留。

    与 test_data_integrity 的既有断言同源——新编辑器不能把这条兼容路径改坏。
    """
    c, H = web["client"], web["headers"]
    aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]

    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    cfg["workers"]["douyin"]["messages"] = ["在", {"type": "sticker", "name": "比心"}]
    web["config"].write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    body = {"enabled": True, "dailyTime": "09:00", "defaultText": "打卡",
            "targets": [{"friend": "小明", "text": ""}]}
    r = c.post(f"/api/settings/{aid}", headers=H, json=body)
    assert r.status_code == 200, r.text

    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    msgs = cfg["workers"]["douyin"]["messages"]
    assert msgs[0] == "打卡"
    assert {"type": "sticker", "name": "比心"} in msgs
