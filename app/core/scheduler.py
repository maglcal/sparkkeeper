"""调度编排：窗口判断 -> 巡查 -> 账号锁 -> 逐目标 claim -> worker 发送 -> CAS 落账。

这是整个项目最核心的一层，对应上游 core/tasks.py 的组织方式，但不依赖任何具体平台。
"""
from __future__ import annotations

import random
import time

from core import evidence as ev
from core.config import accounts, targets
from core.locks import AccountLocks
from core.models import DispatchOutcome, PatrolReport
from core.notifications import notify
from core.patrol import run_patrol
from core.state import StateStore
from core.workers.registry import WorkerRegistry, UnknownWorker
from utils.logging import get_logger
from utils.timeutil import daily_time_reached, day_key, get_tz, now_in

log = get_logger("scheduler")


class Scheduler:
    def __init__(
        self,
        config: dict,
        registry: WorkerRegistry | None = None,
        store: StateStore | None = None,
        locks: AccountLocks | None = None,
    ):
        self.config = config
        self.registry = registry or WorkerRegistry(config)
        self.store = store or StateStore()
        self.locks = locks or AccountLocks()

    def daily_time_reached(self) -> bool:
        """是否已到当天设定的发送时间点（每天只发一轮，到点后当天一直算到点）。"""
        daily = self.config["dispatch"].get("dailyTime", "09:00")
        now = now_in(get_tz(self.config.get("timezone")))
        return daily_time_reached(now, daily)

    # 兼容旧调用名：语义从"时间窗口"改为"当天是否已到点"
    def in_dispatch_window(self) -> bool:
        return self.daily_time_reached()

    def run(self, *, force: bool = False) -> list[DispatchOutcome]:
        """force=True 用于手动"立即执行一轮"：忽略当天时间点、dispatch 总闸与账号开关，
        即使自动续火花关闭也照发一轮（用户明确点了就是想发）。定时调度 force=False，
        严格遵守所有开关。"""
        if not force and not self.daily_time_reached():
            log.info("尚未到当天发送时间，跳过本轮调度")
            return []

        if not force and not self.config["dispatch"].get("enabled", True):
            log.info("dispatch.enabled=false，跳过")
            return []

        report: PatrolReport | None = None
        if self.config.get("patrol", {}).get("enabled", True):
            report = run_patrol(self.config, self.registry)
            if not report.ok:
                log.warning("巡查发现问题 %d 项，相关账号仍会由后续 claim 逻辑跳过", len(report.issues))
                notify(self.config, "patrol.failed", f"巡查发现 {len(report.issues)} 项问题")

        day = day_key(now_in(get_tz(self.config.get("timezone"))))
        # 手动强制执行时连关闭的账号也发；定时调度只发开启的账号。
        accs = [a for a in accounts(self.config) if (a.enabled or force)]
        tgts = targets(self.config)
        jitter = self.config["dispatch"].get("jitter", {})
        outcomes: list[DispatchOutcome] = []

        for acc in accs:
            with self.locks.acquire(acc.id, timeout=30) as got:
                if not got:
                    log.warning("账号 %s 正被其他任务占用，跳过", acc.id)
                    continue
                outcome = DispatchOutcome(account_id=acc.id)
                delay = random.uniform(
                    float(jitter.get("accountStartMinSeconds", 0)),
                    float(jitter.get("accountStartMaxSeconds", 0)),
                )
                if delay > 0:
                    time.sleep(delay)

                target_ids = list(acc.targets)
                if self.config["dispatch"].get("shuffleTargets", True):
                    random.shuffle(target_ids)

                for tid in target_ids:
                    target = tgts.get(tid)
                    if target is None or not target.enabled:
                        outcome.skipped += 1
                        continue
                    # 续火花一天一条：sent / needs_verification 当天不再重发；
                    # failed 占用一次尝试但允许再试（maxAttemptsPerDay 是失败重试上限），
                    # 否则一次偶发失败就把当天锁死，用户看到的就是"重跑全是跳过"。
                    max_attempts = int(self.config["dispatch"].get("maxAttemptsPerDay", 3))
                    if not self.store.claim(acc.id, tid, day, max_attempts):
                        outcome.skipped += 1
                        continue

                    current = self.store.get(acc.id, tid, day)
                    generation = int(current["generation"]) if current else 0
                    try:
                        worker = self.registry.get(acc.worker)
                        result = worker.send(acc, target)
                    except UnknownWorker as exc:
                        result = self.registry.failure(str(exc))
                    except Exception as exc:  # worker 异常不能让整批任务中断
                        log.exception("worker %s 处理目标 %s 异常", acc.worker, tid)
                        result = self.registry.failure(type(exc).__name__)

                    status = ev.decide_status(result.ok, result.evidence)
                    committed = self.store.finish(
                        acc.id, tid, day, generation, status, result.evidence, result.detail
                    )
                    if not committed:
                        log.warning("状态提交被拒绝（generation 变化），目标 %s 记为跳过", tid)
                        outcome.skipped += 1
                        continue
                    if status == "sent":
                        outcome.sent += 1
                    elif status == "needs_verification":
                        outcome.uncertain += 1
                    else:
                        outcome.failed += 1
                        outcome.errors.append(f"{tid}: {result.detail}")

                    gap = random.uniform(
                        float(jitter.get("targetMinSeconds", 0)),
                        float(jitter.get("targetMaxSeconds", 0)),
                    )
                    if gap > 0:
                        time.sleep(gap)

                outcomes.append(outcome)

        failed = sum(o.failed for o in outcomes)
        sent = sum(o.sent for o in outcomes)
        uncertain = sum(o.uncertain for o in outcomes)
        if failed:
            notify(self.config, "task.failed", f"本轮发送失败 {failed} 个目标")
        if sent or failed or uncertain:
            notify(
                self.config,
                "task.completed",
                f"本轮发送完成：成功 {sent}，失败 {failed}，待核验 {uncertain}",
            )
        log.info("调度完成：%s", [o.__dict__ for o in outcomes])
        return outcomes
