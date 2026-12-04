"""抖音续火花 worker：网页版私信通道。

每个 target 对应一个好友：payload.friend 是好友昵称（必须完全一致），
payload.text 可选，不给就用 options.messages 里按 target 固定挑一句。

发送前后都会回读会话上的火花天数（DOM 里的 streak）：发完如果天数+1，
说明对方今天已经发过、我方补上了这一半，当天真正续上；如果天数没动，
说明只完成了自己这一半，还在等对方回。
"""
from __future__ import annotations

from core.douyin import client
from core.douyin.session import open_browser, profile_ready
from core.models import Account, SendResult, Target
from core.workers.base import Worker
from utils.logging import get_logger

log = get_logger("worker.douyin")

DEFAULT_MESSAGES = ("在", "1", "今日打卡")


class DouyinWorker(Worker):
    name = "douyin"

    def _text(self, target: Target) -> str:
        text = (target.payload or {}).get("text")
        if text:
            return str(text)
        pool = self.options.get("messages") or DEFAULT_MESSAGES
        if isinstance(pool, list) and pool:
            # 固定目标取同一句：同一天重发内容一致，页面回显才好比对
            return str(pool[hash(target.id) % len(pool)])
        return str(pool)

    def health_check(self) -> tuple[bool, str]:
        try:
            import playwright  # noqa: F401
        except Exception:  # noqa: BLE001
            return False, "未安装 playwright，无法使用浏览器通道"
        return True, "ok"

    def send(self, account: Account, target: Target) -> SendResult:
        friend = str((target.payload or {}).get("friend") or target.label or "").strip()
        if not friend:
            return SendResult(False, "none", "target 缺少 payload.friend（好友昵称）")

        if not profile_ready(account.id):
            return SendResult(False, "none", "该账号还没有登录，请先在控制台扫码登录")

        text = self._text(target)
        before = None
        after = None
        try:
            # headless 必须为 False：无头模式会被安全 SDK 识别，私信页不可用
            with open_browser(account.id, headless=False) as ctx:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                state = client.open_im(page)
                if state.state != "logged_in":
                    return SendResult(False, "none", f"登录态不可用：{state.detail}")

                before = client.read_streak(page, friend)
                ok, evidence, detail = client.send_message(page, friend, text)
                if not ok:
                    return SendResult(False, evidence, detail)

                # 回读火花：单方发送不会让天数+1，天数变化才说明当天双向已完成
                after = client.read_streak(page, friend)
                tail = ""
                if before is not None and after is not None:
                    if after.days > before.days:
                        tail = f"火花 {before.days}→{after.days} 天，当天已续上"
                    elif after.exists:
                        tail = f"火花仍为 {after.days} 天（{after}），等对方回复后才算续上"
                    else:
                        tail = "该会话没有火花记录，需连续 3 天双向互动才会点亮"

                return SendResult(True, evidence, f"{detail}；{tail}" if tail else detail)
        except Exception as exc:  # noqa: BLE001
            log.exception("发送异常 account=%s target=%s", account.id, target.id)
            return SendResult(False, "none", f"{type(exc).__name__}: {exc}")
