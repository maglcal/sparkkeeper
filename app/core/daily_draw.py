"""窗口模式下「每天每账号一个随机发送时刻」的抽签与持久化。

设计要点（2026-12-18）：
- 抽签必须落盘：定时器每 60 秒醒一次，若每轮重抽，行为会退化成
  「窗口开始就发」，容器重启还会换时刻；
- 键 = 窗口起始日 | 账号 id。同一天同一账号只抽一次，重启不重抽；
  用户改窗口 → instance_start 变 → 自动换键重抽；
- 窗口已过才抽签（容器停机后补启动）时，时刻自然落在过去 →
  立即判定到点，行为等同旧版「到点后当天一直算到点」的补发语义；
- 抽签文件与心跳文件同目录，单写者（cron 进程）为主，读改写用
  临时文件 + os.replace 原子替换，最坏情况丢一次并发抽签（随机时刻
  本来就允许不同），发送幂等仍由状态库 claim 保证。
"""
from __future__ import annotations

import json
import os
import random
from datetime import datetime, timedelta
from pathlib import Path

from utils.logging import get_logger

log = get_logger("daily_draw")


def draw_path() -> Path:
    explicit = os.getenv("SPARKFLOW_DRAW_FILE", "").strip()
    if explicit:
        return Path(explicit)
    state_file = Path(os.getenv("SPARKFLOW_STATE_FILE", "data/state.db"))
    return state_file.parent / "daily-draw.json"


def _load() -> dict[str, str]:
    try:
        data = json.loads(draw_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _save(data: dict[str, str]) -> None:
    p = draw_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def account_moment(
    account_id: str,
    inst_start: datetime,
    dur_minutes: int,
    now: datetime,
) -> datetime:
    """返回该账号本窗口的随机发送时刻；当天（本窗口）首次调用时抽签并落盘。"""
    key = f"{inst_start.date().isoformat()}|{account_id}"
    data = _load()
    raw = data.get(key)
    if raw:
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            pass  # 坏值当没抽过，重抽

    offset = random.randrange(dur_minutes + 1) if dur_minutes > 0 else 0
    moment = inst_start + timedelta(minutes=offset)
    data[key] = moment.isoformat()
    # 只留 3 天内的键，文件不会无限涨
    cutoff = (now - timedelta(days=3)).date().isoformat()
    data = {k: v for k, v in data.items() if k.split("|", 1)[0] >= cutoff}
    try:
        _save(data)
    except OSError:
        # 抽签文件写不出去（只读介质等）：本次仍用抽到的值，下一轮会重抽
        log.exception("抽签落盘失败，本轮沿用内存值")
    log.info(
        "账号 %s 本窗口随机发送时刻已抽签：%s",
        account_id,
        moment.strftime("%Y-%m-%d %H:%M"),
    )
    return moment
