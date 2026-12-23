"""调度编排：窗口判断 -> 巡查 -> 账号锁 -> 逐目标 claim -> worker 发送 -> CAS 落账。

这是整个项目最核心的一层：调度编排，不依赖任何具体平台。
"""
from __future__ import annotations

import random
import time

from core import evidence as ev
from core.config import accounts, targets
from core.daily_draw import account_moment
from core.locks import AccountLocks
from core.models import DispatchOutcome, PatrolReport
from core.notifications import notify
from core.patrol import run_patrol
from core.state import StateStore
from core.workers.registry import WorkerRegistry, UnknownWorker
from utils.logging import get_logger
from utils.timeutil import (
    daily_time_reached,
    day_key,
    get_tz,
    now_in,
    window_config,
    window_duration_minutes,
    window_instance_start,
)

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
        """是否已到当天设定的发送时间点（每天只发一轮，到点后当天一直算到点）。

        随机窗口模式（dispatch.windowStart/windowEnd）：到点 = 当前所处窗口已开启；
        窗口内每个账号再各等自己的随机时刻（见 run()）。
        """
        now = now_in(get_tz(self.config.get("timezone")))
        win = window_config(self.config["dispatch"])
        if win:
            return now >= window_instance_start(now, *win)
        daily = self.config["dispatch"].get("dailyTime", "09:00")
        return daily_time_reached(now, daily)

    # 兼容旧调用名：语义从"时间窗口"改为"当天是否已到点"
    def in_dispatch_window(self) -> bool:
        return self.daily_time_reached()

    def run(self, *, force: bool = False, should_cancel=None) -> list[DispatchOutcome]:
        """force=True 用于手动"立即执行一轮"：忽略当天时间点、dispatch 总闸与账号开关，
        即使自动续火花关闭也照发一轮（用户明确点了就是想发）。定时调度 force=False，
        严格遵守所有开关。

        should_cancel：可选回调，返回 True 时在账号/目标间隙提前收工（协作式取消）。
        """
        def cancelled() -> bool:
            return bool(should_cancel and should_cancel())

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

        now = now_in(get_tz(self.config.get("timezone")))
        day = day_key(now)
        # 手动强制执行时连关闭的账号也发；定时调度只发开启的账号。
        accs = [a for a in accounts(self.config) if (a.enabled or force)]
        tgts = targets(self.config)
        jitter = self.config["dispatch"].get("jitter", {})
        # 随机窗口：窗口开启只是总闸，每个账号还要等自己抽到的时刻
        win = window_config(self.config["dispatch"])
        win_inst = window_instance_start(now, *win) if win else None
        win_dur = window_duration_minutes(*win) if win else None
        outcomes: list[DispatchOutcome] = []

        for acc in accs:
            if cancelled():
                log.warning("本轮收到取消信号，停止后续账号（已完成的目标不回滚）")
                break
            if not force and win_inst is not None:
                # 当天首次走到这里才抽签并落盘；窗口没开不会进到这（上面已拦）
                moment = account_moment(acc.id, win_inst, win_dur, now)
                if now < moment:
                    # 每分钟一轮，等窗口内随机时刻的账号会反复走到这：
                    # debug 级别，抽签本身已 info 报过一次
                    log.debug(
                        "账号 %s 随机时刻 %s 未到，本轮跳过",
                        acc.id,
                        moment.strftime("%H:%M"),
                    )
                    continue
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
                    if cancelled():
                        log.warning("本轮收到取消信号，停止账号 %s 的后续目标", acc.id)
                        break
                    target = tgts.get(tid)
                    if target is None or not target.enabled:
                        outcome.skipped += 1
                        continue
                    # 续火花一天一条：sent / needs_verification 当天不再重发；
                    # failed 占用一次尝试但允许再试（maxAttemptsPerDay 是失败重试上限），
                    # 否则一次偶发失败就把当天锁死，用户看到的就是"重跑全是跳过"。
                    max_attempts = int(self.config["dispatch"].get("maxAttemptsPerDay", 3))
                    # 失败重试要摊开：定时器一分钟一轮，若不限间隔，三次机会会在三分钟
                    # 内全部烧完，之后一整天不再尝试。默认失败后隔 20 分钟才允许再试。
                    # 手动「立即执行」是用户明确要现在发，不受这个间隔限制。
                    retry_gap = 0 if force else int(
                        self.config["dispatch"].get("retryGapMinutes", 20)
                    ) * 60
                    # 状态库异常（锁冲突/磁盘满）只该跳过这一个目标，不该整轮中断；
                    # 旧实现让 IntegrityError 冒到 run_tasks 外层，当天所有目标全废。
                    try:
                        claimed = self.store.claim(
                            acc.id, tid, day, max_attempts,
                            min_retry_seconds=retry_gap, force=force,
                        )
                    except Exception:  # noqa: BLE001
                        log.exception("状态占位失败，跳过目标 %s/%s", acc.id, tid)
                        outcome.skipped += 1
                        continue
                    if not claimed:
                        outcome.skipped += 1
                        # 细分跳过原因：日志必须分清"已完成"、"失败在冷却中
                        #稍后还会试"、"次数用尽"——混成一句"今天已处理过"会
                        # 让用户以为失败就不管了（2026-12-07 现场反馈）。
                        try:
                            row = self.store.get(acc.id, tid, day)
                        except Exception:  # noqa: BLE001
                            row = None
                        if row:
                            st = row.get("status")
                            if st in ("sent", "needs_verification"):
                                outcome.skipped_done += 1
                            elif st == "failed":
                                if int(row.get("attempts") or 0) >= max_attempts:
                                    outcome.skipped_exhausted += 1
                                else:
                                    # claim 只在冷却期挡住失败目标，能走到这
                                    # 且没被占位的 failed 必然在冷却中
                                    outcome.skipped_cooling += 1
                        continue

                    try:
                        current = self.store.get(acc.id, tid, day)
                    except Exception:  # noqa: BLE001
                        log.exception("读取占位记录失败，跳过目标 %s/%s", acc.id, tid)
                        outcome.skipped += 1
                        continue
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
                    try:
                        committed = self.store.finish(
                            acc.id, tid, day, generation, status, result.evidence, result.detail
                        )
                    except Exception:  # noqa: BLE001
                        log.exception("状态提交失败，目标 %s 记为待核验", tid)
                        outcome.uncertain += 1
                        continue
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
            text = f"本轮发送失败 {failed} 个目标"
            # 登录态类失败必须把原因带上（2026-12-23 盲区）：账号失效当天
            # 推的只有「失败 9 个目标」，不区分登录态失效/昵称写错/网络问题，
            # 用户收到通知也不知道该去重新扫码。失败明细（outcome.errors）里
            # 含「登录」的都是登录态问题：未登录 / 登录态不可用 / 疑似降级。
            errors = [e for o in outcomes for e in o.errors]
            login_n = sum(1 for e in errors if "登录" in e)
            if login_n:
                text += f"；其中 {login_n} 个是登录态失效，请到控制台重新扫码登录"
            notify(self.config, "task.failed", text)
        if sent or failed or uncertain:
            notify(
                self.config,
                "task.completed",
                f"本轮发送完成：成功 {sent}，失败 {failed}，待核验 {uncertain}",
            )
        # 空轮次静默：到点后定时器每分钟跑一轮，全部处理完后整天刷"调度完成"
        # 是纯噪音（2026-12-07 用户反馈）。本轮没有任何发送/失败/待核验就不打。
        # 手动 force 例外：用户点了「立即执行」，哪怕全是跳过也要给反馈。
        if force or sent or failed or uncertain:
            log.info("调度完成：%s", [o.__dict__ for o in outcomes])
        return outcomes
