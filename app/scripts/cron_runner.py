"""常驻定时器：每天到设定时间点跑一轮，每个好友当天只发一条。

续火花的语义是"每天一条消息即可点亮"，所以：
- 每 60 秒醒来一次，仅判断是否已到当天的发送时间点（dispatch.dailyTime）；
- 到点后触发一轮调度；是否"今天已发过"由状态库按 (账号, 好友, 日期) 唯一键幂等保证，
  重复触发不会给同一好友重复发送，无需 intervalMinutes / 时间窗口这些参数。
"""
from __future__ import annotations

import argparse
import os
import time

from core.config import load_config
from core.dispatcher import run_tasks
from core.scheduler_status import write_heartbeat
from utils.logging import get_logger, setup_logging
from utils.timeutil import day_key, get_tz, now_in

setup_logging()
log = get_logger("cron")

CHECK_INTERVAL_SECONDS = 60


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--loop", action="store_true", help="常驻循环；不带则立即跑一轮")
    p.add_argument("--once", action="store_true", help="只跑一轮（默认，忽略时间点）")
    args = p.parse_args()

    config = load_config()
    last_run_at: float | None = None
    last_outcomes: list[dict] = []
    last_error = ""
    # 当天是否已打过"到点"日志：到点后每分钟一轮，逐轮打日志会刷一整天
    # （2026-12-07 用户反馈），改成每天只报一次锚点，之后只报有实际动作的轮次。
    announced_day = ""

    def heartbeat(*, reached: bool = False, running: bool = False) -> None:
        # 心跳写不出去绝不能把定时进程带死（尤其在异常分支里调用时）
        try:
            now = now_in(get_tz(config.get("timezone")))
            write_heartbeat(
                {
                    "pid": os.getpid(),
                    "now": now.isoformat(timespec="seconds"),
                    "timezone": config.get("timezone", "Asia/Shanghai"),
                    "dailyTime": config.get("dispatch", {}).get("dailyTime", "09:00"),
                "windowStart": config.get("dispatch", {}).get("windowStart", ""),
                "windowEnd": config.get("dispatch", {}).get("windowEnd", ""),
                    "dispatchEnabled": bool(config.get("dispatch", {}).get("enabled", True)),
                    "reached": reached,
                    "running": running,
                    "lastRunAt": last_run_at,
                    "lastOutcomes": last_outcomes,
                    "lastError": last_error,
                }
            )
        except Exception:  # noqa: BLE001
            log.exception("写心跳失败（不影响调度）")

    # 启动即检查一次：未到当天时间点会跳过；到点则补发当天一条。
    # 启动阶段异常不能让整个定时进程退出，否则 Web 仍在跑、调度却早已死了。
    try:
        from core.scheduler import Scheduler

        reached = bool(config.get("dispatch", {}).get("enabled", True)) and Scheduler(config).daily_time_reached()
        heartbeat(reached=reached)
        outcomes = run_tasks(config)
        if reached:
            last_run_at = time.time()
            last_outcomes = outcomes
        heartbeat(reached=reached)
    except Exception as exc:  # noqa: BLE001
        last_error = f"{type(exc).__name__}: {exc}"
        log.exception("启动时调度异常，将继续等待下一轮：%s", last_error)
        heartbeat()
    if not args.loop:
        return 0

    while True:
        time.sleep(CHECK_INTERVAL_SECONDS)
        # 每轮重新读配置：控制台改了发送时间/目标后立即生效，不必重启容器
        try:
            config = load_config()
        except Exception as exc:  # noqa: BLE001
            last_error = f"重新加载配置失败：{type(exc).__name__}"
            log.warning("重新加载配置失败，沿用上一份：%s", type(exc).__name__)
            heartbeat()
            continue
        if not config.get("dispatch", {}).get("enabled", True):
            heartbeat()
            continue
        # 只判断"是否到点"；重复触发由状态库按天去重挡住
        from core.scheduler import Scheduler

        try:
            reached = Scheduler(config).daily_time_reached()
            heartbeat(reached=reached)
            if reached:
                # 每天只报一次"到点"；空轮次的"调度完成"由 scheduler 自己静默
                today = day_key(now_in(get_tz(config.get("timezone"))))
                if today != announced_day:
                    log.info("已到每天发送时间，开始一轮调度")
                    announced_day = today
                last_outcomes = run_tasks(config)
                last_run_at = time.time()
                last_error = ""
                heartbeat(reached=True)
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            log.exception("定时调度异常：%s", last_error)
            heartbeat()


if __name__ == "__main__":
    raise SystemExit(main())
