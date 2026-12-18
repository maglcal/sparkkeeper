from __future__ import annotations

import os
import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

# 固定 +8 兜底时区：tzdata 缺失等极端情况下调度仍能按中国时间工作，
# 而不是让 ZoneInfoNotFoundError 每轮炸掉定时器
_FALLBACK_TZ = timezone(timedelta(hours=8), "UTC+08:00")


def get_tz(name: str | None = None):
    try:
        return ZoneInfo(name or os.getenv("TZ", "Asia/Shanghai"))
    except Exception:  # ZoneInfoNotFoundError 等：降级到固定 +8，保证调度不中断
        return _FALLBACK_TZ


def now_in(tz: ZoneInfo) -> datetime:
    return datetime.now(tz)


def day_key(now: datetime) -> str:
    return now.strftime("%Y-%m-%d")


def in_window(now: datetime, start_hour: int, end_hour: int) -> bool:
    """支持跨零点窗口，例如 22 -> 6。保留给其他模块兼容；续火花调度已不用窗口。"""
    h = now.hour
    if start_hour <= end_hour:
        return start_hour <= h < end_hour
    return h >= start_hour or h < end_hour


def parse_daily_time(value: str | None) -> tuple[int, int]:
    """把 "HH:MM" 解析成 (时, 分)，非法值回退到 09:00。"""
    try:
        hh, mm = str(value or "09:00").split(":", 1)
        h, m = int(hh), int(mm)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except (ValueError, TypeError):
        pass
    return 9, 0


_HHMM_RE = re.compile(r"^(?:[01]?\d|2[0-3]):[0-5]\d$")


def valid_daily_time(value) -> bool:
    """严格校验 "HH:MM"（不回退默认值）。用于配置迁移与保存时的成对字段校验。"""
    return bool(_HHMM_RE.match(str(value or "").strip()))


def daily_time_reached(now: datetime, value: str | None) -> bool:
    """当前本地时间是否已到达当天设定的发送时间点。到点后当天一直算已到点。"""
    h, m = parse_daily_time(value)
    return (now.hour, now.minute) >= (h, m)


def window_config(dispatch) -> tuple[str, str] | None:
    """从 dispatch 配置取随机时间窗口 (start, end)；未配置或不合法返回 None。

    两个字段必须同时存在且都是合法 "HH:MM" 才算窗口模式（config._migrate
    已保证成对落盘，这里再防御一次运行期读到的坏配置）。
    """
    if not isinstance(dispatch, dict):
        return None
    ws = str(dispatch.get("windowStart") or "").strip()
    we = str(dispatch.get("windowEnd") or "").strip()
    if valid_daily_time(ws) and valid_daily_time(we):
        return ws, we
    return None


def window_instance_start(now: datetime, start: str, end: str) -> datetime:
    """窗口模式下当前所处（或即将所处）窗口的起始时刻。

    - 不跨零点（start <= end，含起=止的单点退化）：今天 start；
    - 跨零点（start > end）：now < end 属于昨天开的那个窗口，返回昨天 start；
      否则今天 start（还没到，等晚上开窗）。
    调用方用 `now >= instance_start` 判到点：窗口已开=真，还没开=假。
    """
    sh, sm = parse_daily_time(start)
    eh, em = parse_daily_time(end)
    s_min, e_min = sh * 60 + sm, eh * 60 + em
    s = datetime.combine(now.date(), time(sh, sm), tzinfo=now.tzinfo)
    if s_min <= e_min:
        return s
    e = datetime.combine(now.date(), time(eh, em), tzinfo=now.tzinfo)
    if now < e:
        return s - timedelta(days=1)
    return s


def window_duration_minutes(start: str, end: str) -> int:
    """窗口时长（分钟）。起=止 → 0（单点）；跨零点 → 加一天。"""
    sh, sm = parse_daily_time(start)
    eh, em = parse_daily_time(end)
    delta = (eh * 60 + em) - (sh * 60 + sm)
    if delta < 0:
        delta += 24 * 60
    return delta


def minutes_ago(now: datetime, minutes: int) -> datetime:
    return now - timedelta(minutes=minutes)
