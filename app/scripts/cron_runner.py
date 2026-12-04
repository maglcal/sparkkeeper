"""常驻定时器：每天到设定时间点跑一轮，每个好友当天只发一条。

续火花的语义是"每天一条消息即可点亮"，所以：
- 每 60 秒醒来一次，仅判断是否已到当天的发送时间点（dispatch.dailyTime）；
- 到点后触发一轮调度；是否"今天已发过"由状态库按 (账号, 好友, 日期) 唯一键幂等保证，
  重复触发不会给同一好友重复发送，无需 intervalMinutes / 时间窗口这些参数。
"""
from __future__ import annotations

import argparse
import time

from core.config import load_config
from core.dispatcher import run_tasks
from utils.logging import get_logger, setup_logging

setup_logging()
log = get_logger("cron")

CHECK_INTERVAL_SECONDS = 60


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--loop", action="store_true", help="常驻循环；不带则立即跑一轮")
    p.add_argument("--once", action="store_true", help="只跑一轮（默认，忽略时间点）")
    args = p.parse_args()

    config = load_config()
    # 启动即检查一次：未到当天时间点会跳过；到点则补发当天一条。
    # 同一好友当天是否已发由状态库幂等保证，重复检查不会重复发送。
    run_tasks(config)
    if not args.loop:
        return 0

    while True:
        time.sleep(CHECK_INTERVAL_SECONDS)
        # 每轮重新读配置：控制台改了发送时间/目标后立即生效，不必重启容器
        try:
            config = load_config()
        except Exception as exc:  # noqa: BLE001
            log.warning("重新加载配置失败，沿用上一份：%s", type(exc).__name__)
        if not config.get("dispatch", {}).get("enabled", True):
            continue
        # 只判断"是否到点"；重复触发由状态库按天去重挡住
        from core.scheduler import Scheduler

        try:
            if Scheduler(config).daily_time_reached():
                run_tasks(config)
        except Exception as exc:
            log.exception("定时调度异常：%s", type(exc).__name__)


if __name__ == "__main__":
    raise SystemExit(main())
