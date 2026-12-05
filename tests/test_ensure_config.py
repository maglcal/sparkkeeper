"""老配置自愈的回归测试。

2026-12-04 现场：飞牛 etc 里留着最初安装时的示例配置（demo-account / noop /
dispatch.window），页面因此显示「配置里没有抖音账号」，扫码按钮全灰。
ensure_config 负责在容器启动时把这种旧结构迁移成可用结构，这里是它的护栏。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "app" / "scripts" / "ensure_config.py"

OLD = {
    "version": 1,
    "appName": "sparkflow-nas",
    "dispatch": {
        "enabled": True,
        "window": {"startHour": 10, "endHour": 18, "intervalMinutes": 20},
        "maxAttemptsPerDay": 2,
    },
    "patrol": {"enabled": True, "offsetMinutesBeforeWindow": 30},
    "accounts": [
        {
            "id": "demo-account",
            "label": "示例账号",
            "enabled": True,
            "worker": "noop",
            "targets": ["demo-target-1"],
        }
    ],
    "targets": [{"id": "demo-target-1", "label": "示例目标", "enabled": True, "payload": {}}],
    "workers": {"noop": {"enabled": True}},
}


@pytest.fixture()
def script():
    spec = importlib.util.spec_from_file_location("ensure_config", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _write(tmp_path: Path) -> Path:
    p = tmp_path / "config.json"
    p.write_text(json.dumps(OLD, ensure_ascii=False), encoding="utf-8")
    return p


def test_old_config_gets_douyin_account_and_daily_time(script, tmp_path, monkeypatch):
    p = _write(tmp_path)
    monkeypatch.setenv("SPARKFLOW_CONFIG_FILE", str(p))

    assert script.main() == 0
    data = json.loads(p.read_text(encoding="utf-8"))

    douyin = [a for a in data["accounts"] if a.get("worker") == "douyin"]
    assert len(douyin) == 1, "旧配置必须补出一个抖音账号，否则前端下拉是空的"
    assert douyin[0]["id"] == "douyin-main"
    assert "douyin" in data["workers"], "账号引用的 worker 必须同时有定义"
    assert "window" not in data["dispatch"], "旧时间窗应被移除"
    assert data["dispatch"]["dailyTime"] == "09:00"
    assert data["dispatch"]["maxAttemptsPerDay"] == 3, "失败重试上限应抬到 3（sent 仍按天去重）"
    assert "offsetMinutesBeforeWindow" not in data["patrol"]


def test_backup_written_and_rerun_is_idempotent(script, tmp_path, monkeypatch):
    p = _write(tmp_path)
    monkeypatch.setenv("SPARKFLOW_CONFIG_FILE", str(p))

    script.main()
    baks = list(tmp_path.glob("config.json.bak-*"))
    assert len(baks) == 1, "迁移前必须留一份备份"

    snapshot = p.read_text(encoding="utf-8")
    assert script.main() == 0
    assert len(list(tmp_path.glob("config.json.bak-*"))) == 1, "结构已正常时不应再备份"
    assert p.read_text(encoding="utf-8") == snapshot


def test_healthy_config_untouched(script, tmp_path, monkeypatch):
    p = tmp_path / "config.json"
    good = {
        "dispatch": {"enabled": True, "dailyTime": "08:30", "maxAttemptsPerDay": 3},
        "patrol": {"enabled": True},
        "accounts": [
            {"id": "douyin-main", "label": "主号", "enabled": True,
             "worker": "douyin", "targets": []}
        ],
        "targets": [],
        "workers": {"douyin": {"enabled": True}},
    }
    p.write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("SPARKFLOW_CONFIG_FILE", str(p))

    assert script.main() == 0
    assert json.loads(p.read_text(encoding="utf-8")) == good
    assert not list(tmp_path.glob("config.json.bak-*"))


def test_empty_accounts_list_is_respected(script, tmp_path, monkeypatch):
    """新装默认 / 用户主动删光账号：启动时不能再自动造一个账号出来。"""
    p = tmp_path / "config.json"
    cfg = {
        "dispatch": {"enabled": True, "dailyTime": "09:00", "maxAttemptsPerDay": 3},
        "patrol": {"enabled": True},
        "accounts": [],
        "targets": [],
        "workers": {"douyin": {"enabled": True}},
    }
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("SPARKFLOW_CONFIG_FILE", str(p))

    assert script.main() == 0
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["accounts"] == [], "空账号数组必须保持为空，由用户自己新建"
    assert data["targets"] == []


def test_bundled_template_ships_no_account():
    """安装包里的默认配置不能内置账号/好友占位。"""
    from core.config import _validate  # noqa: PLC0415

    tpl_path = Path(__file__).resolve().parents[1] / "config.example.json"
    tpl = json.loads(tpl_path.read_text(encoding="utf-8"))
    assert tpl["accounts"] == [], "新装不应内置账号"
    assert tpl["targets"] == [], "也不应内置示例好友"
    _validate(tpl)
