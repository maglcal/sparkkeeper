"""发送前巡查：只读核对 worker 健康与配置完整性，不触发任何发送。"""
from __future__ import annotations

from core.config import accounts, targets
from core.models import PatrolIssue, PatrolReport
from core.workers.registry import WorkerRegistry


def run_patrol(config: dict, registry: WorkerRegistry) -> PatrolReport:
    accs = accounts(config)
    tgts = targets(config)
    report = PatrolReport(ok=True, checked_accounts=0)

    for acc in accs:
        if not acc.enabled:
            continue
        report.checked_accounts += 1
        ok, msg = registry.health(acc.worker)
        if not ok:
            report.ok = False
            report.issues.append(PatrolIssue(acc.id, "worker_unhealthy", msg))
        for tid in acc.targets:
            if tid not in tgts or not tgts[tid].enabled:
                report.issues.append(
                    PatrolIssue(acc.id, "target_missing", f"目标不存在或已禁用：{tid}")
                )
                report.ok = False
    return report
