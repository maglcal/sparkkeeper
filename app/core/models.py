from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Target:
    id: str
    label: str
    enabled: bool = True
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Account:
    id: str
    label: str
    enabled: bool = True
    worker: str = "noop"
    targets: tuple[str, ...] = ()


@dataclass
class SendResult:
    """worker 发送结果。evidence 决定状态机如何落账。"""

    ok: bool
    evidence: str = "none"  # server_confirmed | page_echo | receipt_only | none
    detail: str = ""


@dataclass
class PatrolIssue:
    account_id: str
    kind: str  # worker_unhealthy | target_missing | config_invalid
    detail: str


@dataclass
class PatrolReport:
    ok: bool
    issues: list[PatrolIssue] = field(default_factory=list)
    checked_accounts: int = 0


@dataclass
class DispatchOutcome:
    account_id: str
    skipped: int = 0
    sent: int = 0
    failed: int = 0
    uncertain: int = 0
    # 跳过原因细分（给日志文案用：已完成 / 失败冷却中 / 次数用尽）。
    # skipped 仍是总数，三者之和 ≤ skipped，差值是"其他跳过"。
    # 字段必须排在 uncertain 之后：日志 humanize 的正则按 dict 顺序抠数字。
    skipped_done: int = 0
    skipped_cooling: int = 0
    skipped_exhausted: int = 0
    errors: list[str] = field(default_factory=list)
