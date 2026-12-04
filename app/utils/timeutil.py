from __future__ import annotations

import os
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


def daily_time_reached(now: datetime, value: str | None) -> bool:
    """当前本地时间是否已到达当天设定的发送时间点。到点后当天一直算已到点。"""
    h, m = parse_daily_time(value)
    return (now.hour, now.minute) >= (h, m)


def minutes_ago(now: datetime, minutes: int) -> datetime:
    return now - timedelta(minutes=minutes)
