"""数据完整性回归：好友目标去重、并发占位、凭据不落 config.json。

2026-12-05 审查发现的三个真 bug：
① 两个账号选同一个好友时，保存接口把同 id 的 target 追加成两条（实测 1→2→3 无限涨），
   调度时同一好友还会被当成两个目标各发一次；
② Web 与 cron 是两个进程，各自判定"当天还没记录"后同时 INSERT，撞主键抛
   IntegrityError 把整轮调度打断；且每条连接都执行 PRAGMA journal_mode=WAL，
   并发写会返回 "attempt to write a readonly database"（压测 150 组里 148 次）；
③ 通知凭据（Bark deviceKey / Webhook URL）明文写进 config.json（默认 0644）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import threading
from pathlib import Path

import pytest

from core import secrets
from core.config import ConfigError, _migrate, _validate
from core.state import StateStore

ROOT = Path(__file__).resolve().parents[1]


def _cfg(**over):
    base = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    base.update(over)
    return base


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
            "secrets": tmp_path / "secrets.json",
            "tmp": tmp_path,
        }


# ---------------------------------------------------------------- 好友目标去重
def test_same_friend_in_two_accounts_kept_once(web):
    c, H = web["client"], web["headers"]
    a1 = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
    a2 = c.post("/api/accounts", headers=H, json={"label": "B"}).json()["id"]
    body = {"enabled": True, "dailyTime": "09:00", "defaultText": "在",
            "targets": [{"friend": "小明", "text": ""}]}
    for aid in (a1, a2):
        assert c.post(f"/api/settings/{aid}", headers=H, json=body).status_code == 200

    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    ids = [t["id"] for t in cfg["targets"]]
    assert len(ids) == 1, f"同一好友只能有一条 target，实际 {ids}"
    assert cfg["accounts"][0]["targets"] == cfg["accounts"][1]["targets"] == ids


def test_repeated_save_does_not_grow_targets(web):
    c, H = web["client"], web["headers"]
    aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
    body = {"enabled": True, "dailyTime": "09:00", "defaultText": "在",
            "targets": [{"friend": "小明", "text": ""}, {"friend": "小红", "text": "在吗"}]}
    for _ in range(3):
        assert c.post(f"/api/settings/{aid}", headers=H, json=body).status_code == 200
    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    assert len(cfg["targets"]) == 2


def test_settings_roundtrip_keeps_sticker(web):
    """目标行填了表情名：保存→落盘 payload.sticker→读回原样带回。"""
    c, H = web["client"], web["headers"]
    aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]
    body = {"enabled": True, "dailyTime": "09:00", "defaultText": "在",
            "targets": [{"friend": "小明", "text": "", "sticker": "比心"}]}
    assert c.post(f"/api/settings/{aid}", headers=H, json=body).status_code == 200

    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    payload = cfg["targets"][0]["payload"]
    assert payload["sticker"] == "比心"
    assert payload["text"] == ""

    got = c.get(f"/api/settings/{aid}", headers=H).json()
    assert got["targets"][0]["sticker"] == "比心"
    assert got["defaultText"] == "在"

    # 清空表情名恢复发文字
    body["targets"][0]["sticker"] = ""
    assert c.post(f"/api/settings/{aid}", headers=H, json=body).status_code == 200
    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    assert "sticker" not in cfg["targets"][0]["payload"]


def test_settings_save_preserves_manual_sticker_pool(web):
    """手工往 messages 池里加的字典条目（原生表情）不被界面保存冲掉。"""
    c, H = web["client"], web["headers"]
    aid = c.post("/api/accounts", headers=H, json={"label": "A"}).json()["id"]

    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    cfg["workers"]["douyin"]["messages"] = ["在", {"type": "sticker", "name": "比心"}]
    web["config"].write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    body = {"enabled": True, "dailyTime": "09:00", "defaultText": "打卡",
            "targets": [{"friend": "小明", "text": ""}]}
    assert c.post(f"/api/settings/{aid}", headers=H, json=body).status_code == 200

    cfg = json.loads(web["config"].read_text(encoding="utf-8"))
    msgs = cfg["workers"]["douyin"]["messages"]
    assert msgs[0] == "打卡"
    assert {"type": "sticker", "name": "比心"} in msgs

    # 默认内容读回时要跳过字典条目，不能把 str(dict) 当默认文字
    got = c.get(f"/api/settings/{aid}", headers=H).json()
    assert got["defaultText"] == "打卡"


def test_validate_rejects_duplicate_target_id():
    cfg = _cfg()
    t = {"id": "dy-x", "label": "x", "enabled": True, "payload": {"friend": "x"}}
    cfg["targets"] = [t, dict(t)]
    with pytest.raises(ConfigError, match="重复"):
        _validate(cfg)


def test_migrate_dedupes_legacy_duplicates():
    cfg = _cfg()
    t = {"id": "dy-x", "label": "x", "enabled": True, "payload": {"friend": "x"}}
    cfg["targets"] = [t, dict(t), {"id": "dy-y", "label": "y", "enabled": True, "payload": {}}]
    _migrate(cfg)
    assert [x["id"] for x in cfg["targets"]] == ["dy-x", "dy-y"]


def test_ensure_config_merges_duplicates(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "ensure_config_dedupe", ROOT / "app" / "scripts" / "ensure_config.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)

    cfg = _cfg()
    t = {"id": "dy-x", "label": "x", "enabled": True, "payload": {"friend": "x"}}
    cfg["targets"] = [t, dict(t)]
    p = tmp_path / "config.json"
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("SPARKFLOW_CONFIG_FILE", str(p))
    monkeypatch.setenv("SPARKFLOW_STATE_FILE", str(tmp_path / "state.db"))

    assert mod.main() == 0
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert [x["id"] for x in saved["targets"]] == ["dy-x"]


# ---------------------------------------------------------------- 并发占位
def test_concurrent_first_claim_never_raises(tmp_path):
    store = StateStore(str(tmp_path / "state.db"))
    errors: list[BaseException] = []
    wins: list[bool] = []
    barrier = threading.Barrier(2)

    def worker(day: str) -> None:
        try:
            barrier.wait()
            wins.append(store.claim("a", "t", day, 3))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    for i in range(80):
        day = f"2026-06-{i:03d}"
        barrier.reset()
        ts = [threading.Thread(target=worker, args=(day,)) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()

    assert not errors, f"首次插入撞主键不能再抛异常：{errors[:2]}"
    assert wins.count(True) == 80, "同一天同一目标只能有一个线程占位成功"


def test_claim_blocks_after_sent(tmp_path):
    store = StateStore(str(tmp_path / "state.db"))
    assert store.claim("a", "t", "2026-06-01", 3) is True
    assert store.claim("a", "t", "2026-06-01", 3) is False, "in_flight 不能重复占位"
    assert store.finish("a", "t", "2026-06-01", 1, "sent", "dom", "ok") is True
    assert store.claim("a", "t", "2026-06-01", 3) is False, "已发送当天不再重发"


def test_force_claim_allow_resend_after_sent(tmp_path):
    """手动「立即执行」勾了忽略时间点后，已发/次数用尽的目标必须能重占。

    2026-12-08 现场 bug：force 轮没把 force 传给 claim，当天 6 个 sent 目标
    全被去重挡住，界面显示发送0/失败0/待核验0，与文案"当天已发也会再发一条"
    矛盾。force 要绕开 sent/次数用尽/冷却，但不能抢 in_flight。
    """
    store = StateStore(str(tmp_path / "state.db"))
    assert store.claim("a", "t", "2026-06-01", 3) is True
    assert store.finish("a", "t", "2026-06-01", 1, "sent", "dom", "ok") is True
    # 普通定时轮仍被挡
    assert store.claim("a", "t", "2026-06-01", 3) is False
    # force 轮放行，generation 递增（CAS 仍有效）
    assert store.claim("a", "t", "2026-06-01", 3, force=True) is True
    assert store.get("a", "t", "2026-06-01")["generation"] == 2
    # force 重占后就是 in_flight：再 force 也不能抢正在发送的目标
    assert store.claim("a", "t", "2026-06-01", 3, force=True) is False


def test_force_claim_allow_exhausted_and_cooling(tmp_path):
    """force 还要绕开失败次数上限与冷却间隔。"""
    store = StateStore(str(tmp_path / "state.db"))
    assert store.claim("a", "t", "2026-06-01", 1) is True
    assert store.finish("a", "t", "2026-06-01", 1, "failed", "none", "err") is True
    assert store.claim("a", "t", "2026-06-01", 1) is False, "次数用尽+冷却：定时轮挡住"
    assert store.claim("a", "t", "2026-06-01", 1, force=True) is True, "force 轮无视次数/冷却放行"


def test_wal_is_set_once_not_per_connection(tmp_path):
    """journal_mode 是库级持久属性；每条连接都设会在并发写下报 readonly database。"""
    store = StateStore(str(tmp_path / "state.db"))
    statements: list[str] = []
    conn = store._conn()
    try:
        conn.set_trace_callback(statements.append)
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    assert not any("journal_mode" in s.lower() for s in statements)


def test_purge_account_removes_rows(tmp_path):
    store = StateStore(str(tmp_path / "state.db"))
    store.claim("a", "t1", "2026-06-01", 3)
    store.claim("a", "t2", "2026-06-01", 3)
    store.claim("b", "t1", "2026-06-01", 3)
    assert store.purge_account("a") == 2
    assert [r["account_id"] for r in store.history()] == ["b"]


# ---------------------------------------------------------------- 凭据不落 config
def test_notification_secrets_go_to_secret_file(web):
    c, H = web["client"], web["headers"]
    r = c.post("/api/notifications", headers=H, json={
        "enabled": True,
        "events": ["task.failed"],
        "bark": {"enabled": True, "baseUrl": "https://api.day.app", "deviceKey": "dev-key-123456"},
        "webhook": {"enabled": True, "url": "https://example.com/hook"},
    })
    assert r.status_code == 200, r.text

    raw = web["config"].read_text(encoding="utf-8")
    assert "dev-key-123456" not in raw, "deviceKey 不许进 config.json"
    assert "example.com/hook" not in raw, "webhook URL 不许进 config.json"
    assert json.loads(raw)["notifications"]["channels"]["bark"]["enabled"] is True

    sec = json.loads(web["secrets"].read_text(encoding="utf-8"))
    assert sec["channels"]["bark"]["deviceKey"] == "dev-key-123456"
    assert sec["channels"]["webhook"]["url"] == "https://example.com/hook"


def test_secret_file_permissions(web):
    if os.name == "nt":
        pytest.skip("Windows 无 POSIX 位")
    web["client"].post("/api/notifications", headers=web["headers"], json={
        "enabled": True, "events": [],
        "webhook": {"enabled": True, "url": "https://example.com/hook"},
    })
    mode = web["secrets"].stat().st_mode & 0o777
    assert mode == 0o600, f"凭据文件必须是 0600，实际 {oct(mode)}"


def test_masked_value_does_not_overwrite(web):
    c, H = web["client"], web["headers"]
    c.post("/api/notifications", headers=H, json={
        "enabled": True, "events": [],
        "bark": {"enabled": True, "baseUrl": "https://api.day.app", "deviceKey": "real-key"},
    })
    # 前端回填的是掩码，用户没改就原样提交 → 不能把掩码当新密钥写进去
    r = c.get("/api/notifications", headers=H).json()
    masked = r["bark"]["deviceKeyMasked"]
    assert masked and masked != "real-key"
    c.post("/api/notifications", headers=H, json={
        "enabled": True, "events": [],
        "bark": {"enabled": True, "baseUrl": "https://api.day.app", "deviceKey": masked},
    })
    assert secrets.get("bark", "deviceKey") == "real-key"


def test_invalid_webhook_scheme_rejected(web):
    r = web["client"].post("/api/notifications", headers=web["headers"], json={
        "enabled": True, "events": [], "webhook": {"enabled": True, "url": "ftp://x"},
    })
    assert r.status_code == 400


def test_legacy_credentials_migrate_out_of_config(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARKFLOW_SECRET_FILE", str(tmp_path / "secrets.json"))
    cfg = {"notifications": {"channels": {
        "bark": {"enabled": True, "deviceKey": "legacy-key"},
        "webhook": {"enabled": True, "url": "https://old.example.com/hook"},
    }}}
    assert secrets.migrate_from_config(cfg) is True
    assert "deviceKey" not in cfg["notifications"]["channels"]["bark"]
    assert "url" not in cfg["notifications"]["channels"]["webhook"]
    assert secrets.get("bark", "deviceKey") == "legacy-key"
    # 幂等：再跑一次没有可迁移字段
    assert secrets.migrate_from_config(cfg) is False


def test_notifications_prefers_secret_file(monkeypatch, tmp_path):
    from core import notifications as N

    monkeypatch.setenv("SPARKFLOW_SECRET_FILE", str(tmp_path / "secrets.json"))
    secrets.put("webhook", "url", "https://secret.example.com/hook")
    channel = {"enabled": True, "url": "https://config.example.com/hook"}
    monkeypatch.delenv("SPARKFLOW_NOTIFY_WEBHOOK_URL", raising=False)
    assert N._setting(channel, "url", "SPARKFLOW_NOTIFY_WEBHOOK_URL", "webhook") == (
        "https://secret.example.com/hook"
    )
    monkeypatch.setenv("SPARKFLOW_NOTIFY_WEBHOOK_URL", "https://env.example.com/hook")
    assert N._setting(channel, "url", "SPARKFLOW_NOTIFY_WEBHOOK_URL", "webhook") == (
        "https://env.example.com/hook"
    )
