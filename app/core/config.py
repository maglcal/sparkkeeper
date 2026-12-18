"""配置加载与校验：文件为主；密钥类字段只从环境变量或 secrets.json 读取。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from core.models import Account, Target


class ConfigError(ValueError):
    pass


def load_config(path: str | None = None) -> dict[str, Any]:
    p = Path(path or os.getenv("SPARKFLOW_CONFIG_FILE", "config.json"))
    if not p.exists():
        raise ConfigError(f"配置文件不存在：{p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("配置根节点必须是对象")
    _migrate(data)
    _validate(data)
    return data


def _migrate(data: dict[str, Any]) -> None:
    """把旧版"时间窗口"配置就地归一为"每天一个时间点 + 一天一条"。

    老配置用 dispatch.window.{startHour,intervalMinutes} 表达"在一段时间内每隔 N 分钟跑"，
    续火花实际只需每天一条。这里取窗口起点 hour 作为 dailyTime，删掉 window。
    "一天一条"由状态库对 sent / needs_verification 按天去重保证；maxAttemptsPerDay
    只是失败后的重试上限，老配置里的 1 会在一次偶发失败后锁死当天，统一抬到 3。
    """
    dispatch = data.get("dispatch")
    if not isinstance(dispatch, dict):
        return
    window = dispatch.pop("window", None)
    if "dailyTime" not in dispatch:
        if isinstance(window, dict):
            hour = max(0, min(23, int(window.get("startHour", 9))))
            dispatch["dailyTime"] = f"{hour:02d}:00"
        else:
            dispatch["dailyTime"] = "09:00"
    try:
        attempts = int(dispatch.get("maxAttemptsPerDay", 0))
    except (TypeError, ValueError):
        attempts = 0
    if attempts < 3:
        dispatch["maxAttemptsPerDay"] = 3
    # 失败重试间隔：定时器一分钟一轮，没有间隔就会把 3 次机会在三分钟内烧完。
    try:
        gap = int(dispatch.get("retryGapMinutes", 0))
    except (TypeError, ValueError):
        gap = 0
    if gap <= 0:
        dispatch["retryGapMinutes"] = 20

    # 随机时间窗口：windowStart/windowEnd 必须成对且都是合法 "HH:MM"，
    # 否则成对删除退回 dailyTime 单点模式——半截窗口比没有窗口更难排查。
    from utils.timeutil import valid_daily_time

    ws = str(dispatch.get("windowStart") or "").strip()
    we = str(dispatch.get("windowEnd") or "").strip()
    if valid_daily_time(ws) and valid_daily_time(we):
        dispatch["windowStart"] = ws
        dispatch["windowEnd"] = we
    else:
        dispatch.pop("windowStart", None)
        dispatch.pop("windowEnd", None)
    patrol = data.get("patrol")
    if isinstance(patrol, dict):
        patrol.pop("offsetMinutesBeforeWindow", None)

    # 旧版保存逻辑会重复追加同名好友的 target（每次保存多一条），
    # 这里按 id 去重保序，避免 _validate 在用户已有坏配置时直接拒绝启动。
    tgts = data.get("targets")
    if isinstance(tgts, list):
        seen: set[str] = set()
        deduped: list[Any] = []
        for t in tgts:
            tid = t.get("id") if isinstance(t, dict) else None
            if not tid or tid in seen:
                continue
            seen.add(tid)
            deduped.append(t)
        if len(deduped) != len(tgts):
            data["targets"] = deduped


def _validate(data: dict[str, Any]) -> None:
    for key in ("dispatch", "patrol", "accounts", "targets", "workers"):
        if key not in data:
            raise ConfigError(f"配置缺少字段：{key}")
    if not isinstance(data["accounts"], list) or not isinstance(data["targets"], list):
        raise ConfigError("accounts / targets 必须是数组")

    target_ids: set[str] = set()
    for t in data["targets"]:
        if not isinstance(t, dict) or not t.get("id"):
            raise ConfigError("每个 target 必须有 id")
        # 同名好友的 id 是名字哈希，两个账号共用同一好友时 id 相同。
        # 旧实现允许同一 id 出现多条（每次保存都追加一份），列表无限膨胀，
        # 调度时同一好友也被当成两个目标各发一次。
        if t["id"] in target_ids:
            raise ConfigError(f"target id 重复：{t['id']}")
        target_ids.add(t["id"])
    account_ids: set[str] = set()
    for a in data["accounts"]:
        if not isinstance(a, dict) or not a.get("id"):
            raise ConfigError("每个 account 必须有 id")
        if a["id"] in account_ids:
            raise ConfigError(f"account id 重复：{a['id']}")
        account_ids.add(a["id"])
        if a.get("worker") not in data["workers"]:
            raise ConfigError(f"account {a['id']} 引用了未定义的 worker：{a.get('worker')}")
        for tid in a.get("targets", []):
            if tid not in target_ids:
                raise ConfigError(f"account {a['id']} 引用了不存在的 target：{tid}")


def accounts(data: dict[str, Any]) -> list[Account]:
    return [
        Account(
            id=a["id"],
            label=a.get("label", a["id"]),
            enabled=bool(a.get("enabled", True)),
            worker=a.get("worker", "noop"),
            targets=tuple(a.get("targets", [])),
        )
        for a in data["accounts"]
        if isinstance(a, dict)
    ]


def targets(data: dict[str, Any]) -> dict[str, Target]:
    return {
        t["id"]: Target(
            id=t["id"],
            label=t.get("label", t["id"]),
            enabled=bool(t.get("enabled", True)),
            payload=t.get("payload", {}),
        )
        for t in data["targets"]
        if isinstance(t, dict) and t.get("id")
    }


def env_secret(env_name: str) -> str:
    """读取密钥/凭据。调用方不得将其写入日志或状态库。"""
    return os.getenv(env_name, "").strip()


def config_path(path: str | None = None) -> Path:
    """配置文件实际路径。与 load_config 用同一个环境变量，避免读 A 写 B。"""
    return Path(path or os.getenv("SPARKFLOW_CONFIG_FILE", "config.json"))


def save_config(data: dict[str, Any], path: str | None = None) -> None:
    """原子保存配置：先写同目录临时文件再替换，避免半写导致 JSON 损坏。

    写入前跑一遍校验，坏配置不落盘。
    """
    _validate(data)
    p = config_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, p)
