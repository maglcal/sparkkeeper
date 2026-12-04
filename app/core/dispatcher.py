"""任务入口聚合：给 CLI / Web / 定时器一个统一调用面。"""
from __future__ import annotations

from core.scheduler import Scheduler


def run_tasks(config: dict, *, force: bool = False) -> list[dict]:
    return [o.__dict__ for o in Scheduler(config).run(force=force)]
