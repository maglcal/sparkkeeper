"""空 worker：用于演示与本地验证，不产生外部副作用。"""
from __future__ import annotations

from core.models import Account, SendResult, Target
from core.workers.base import Worker


class NoopWorker(Worker):
    name = "noop"

    def health_check(self) -> tuple[bool, str]:
        return True, "noop 始终健康"

    def send(self, account: Account, target: Target) -> SendResult:
        return SendResult(ok=True, evidence="receipt_only", detail="noop 回执（演示用）")
