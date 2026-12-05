"""任务入口聚合：给 CLI / Web / 定时器一个统一调用面。"""
from __future__ import annotations

from core.scheduler import Scheduler


def run_tasks(
    config: dict,
    *,
    force: bool = False,
    should_cancel=None,
) -> list[dict]:
    """跑一轮调度。should_cancel 是可选的协作式取消回调（返回 True 表示停止）。

    Playwright 的单个动作是阻塞的，没法安全强杀线程；取消只在「账号之间 /
    目标之间」的检查点生效，已发出去的消息不会回滚。超时与手动取消都由
    WebUI 层通过这个回调传进来。
    """
    return [
        o.__dict__
        for o in Scheduler(config).run(force=force, should_cancel=should_cancel)
    ]
