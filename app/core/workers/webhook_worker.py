"""通用 Webhook worker：把目标 payload 以 HTTP POST 发送到外部端点。

URL 从环境变量读取（配置里只写变量名），避免凭据落盘。
"""
from __future__ import annotations

import httpx

from core.config import env_secret
from core.models import Account, SendResult, Target
from core.workers.base import Worker


class WebhookWorker(Worker):
    name = "webhook"

    def health_check(self) -> tuple[bool, str]:
        url = env_secret(self.options.get("urlEnv", "SPARKFLOW_WEBHOOK_URL"))
        if not url:
            return False, "未配置 Webhook URL 环境变量"
        if not url.startswith(("http://", "https://")):
            return False, "Webhook URL 必须以 http:// 或 https:// 开头"
        return True, "ok"

    def send(self, account: Account, target: Target) -> SendResult:
        ok, msg = self.health_check()
        if not ok:
            return SendResult(ok=False, evidence="none", detail=msg)
        url = env_secret(self.options.get("urlEnv", "SPARKFLOW_WEBHOOK_URL"))
        body = {
            "account": account.id,
            "target": target.id,
            "payload": target.payload,
        }
        try:
            resp = httpx.post(url, json=body, timeout=10.0)
        except httpx.HTTPError as exc:
            return SendResult(ok=False, evidence="none", detail=f"请求失败：{type(exc).__name__}")
        # 2xx 仅代表对方收到，属于本地/传输层回执，不冒充服务端业务确认
        if 200 <= resp.status_code < 300:
            return SendResult(
                ok=True, evidence="receipt_only", detail=f"HTTP {resp.status_code}"
            )
        return SendResult(ok=False, evidence="none", detail=f"HTTP {resp.status_code}")
