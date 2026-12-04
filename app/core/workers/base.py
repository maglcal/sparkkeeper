"""Worker 接口。

替换示例实现时，只需保证 send() 返回可靠的 evidence：
- 能拿到服务端确认 -> server_confirmed
- 仅有页面/应用层回显 -> page_echo
- 只有本地回执 -> receipt_only
- 什么都没有 -> none（结果会被判为 needs_verification，当天不重发）
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from core.models import Account, SendResult, Target


class Worker(ABC):
    name: str = "base"

    def __init__(self, options: dict | None = None) -> None:
        self.options = options or {}

    @abstractmethod
    def health_check(self) -> tuple[bool, str]:
        """只读健康检查，供巡查使用。不得修改状态或触发发送。"""
        raise NotImplementedError

    @abstractmethod
    def send(self, account: Account, target: Target) -> SendResult:
        raise NotImplementedError
