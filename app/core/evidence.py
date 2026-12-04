"""证据分级。

沿用上游"宁可不发，也不重发"的思路：只有明确成功才落 sent；
不确定结果落 needs_verification，当天不自动重发；失败按 attempts 上限控制。
"""

from __future__ import annotations

SERVER_CONFIRMED = "server_confirmed"
PAGE_ECHO = "page_echo"
RECEIPT_ONLY = "receipt_only"
NONE = "none"

_RANK = {NONE: 0, RECEIPT_ONLY: 1, PAGE_ECHO: 2, SERVER_CONFIRMED: 3}


def grade(evidence: str | None) -> int:
    return _RANK.get((evidence or NONE).lower(), 0)


def decide_status(ok: bool, evidence: str | None) -> str:
    """返回目标状态：sent | needs_verification | failed。"""
    if not ok:
        return "failed"
    if grade(evidence) >= grade(RECEIPT_ONLY):
        return "sent"
    # ok=True 但没有任何可核验证据 -> 待核验
    return "needs_verification"
