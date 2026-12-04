"""worker 注册表：按配置启用，未知/未启用 worker 在调度前被拒绝。"""
from __future__ import annotations

from typing import Any

from core.models import SendResult
from core.workers.base import Worker
from core.workers.douyin_worker import DouyinWorker
from core.workers.noop_worker import NoopWorker
from core.workers.script_worker import ScriptWorker
from core.workers.webhook_worker import WebhookWorker

_FACTORIES = {
    "douyin": DouyinWorker,
    "noop": NoopWorker,
    "webhook": WebhookWorker,
    "script": ScriptWorker,
}


class UnknownWorker(ValueError):
    pass


class WorkerRegistry:
    def __init__(self, config: dict[str, Any]):
        self._workers: dict[str, Worker] = {}
        definitions = config.get("workers", {})
        for name, enabled in _FACTORIES.items():
            opts = definitions.get(name, {})
            if not isinstance(opts, dict):
                opts = {}
            if opts.get("enabled", name == "noop"):
                self._workers[name] = enabled(opts)

    def get(self, name: str) -> Worker:
        worker = self._workers.get(name)
        if worker is None:
            raise UnknownWorker(f"worker 未启用或不存在：{name}")
        return worker

    def health(self, name: str) -> tuple[bool, str]:
        try:
            return self.get(name).health_check()
        except UnknownWorker as exc:
            return False, str(exc)

    @staticmethod
    def failure(message: str) -> SendResult:
        return SendResult(ok=False, evidence="none", detail=message)
