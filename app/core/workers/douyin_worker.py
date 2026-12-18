"""抖音续火花 worker：网页版私信通道。

每个 target 对应一个好友：payload.friend 是好友昵称（必须完全一致），
payload.text 可选，不给就用 options.messages 池按天随机挑一条。

消息有两种类型（2026-12-07 起支持原生表情）：
  文字   {"type": "text", "text": "..."}（或直接给字符串）
  表情   {"type": "sticker", "name": "比心"} —— 点抖音表情面板发送原生表情
target 级 payload.sticker 优先于 payload.text；池子里 dict 条目按 type 分发。

发送前后都会回读会话上的火花天数（DOM 里的 streak）：发完如果天数+1，
说明对方今天已经发过、我方补上了这一半，当天真正续上；如果天数没动，
说明只完成了自己这一半，还在等对方回。
"""
from __future__ import annotations

import random

from core.douyin import client
from core.douyin.session import open_browser, profile_ready
from core.models import Account, SendResult, Target
from core.workers.base import Worker
from utils.logging import get_logger
from utils.timeutil import day_key, get_tz, now_in

log = get_logger("worker.douyin")

DEFAULT_MESSAGES = ("在", "1", "今日打卡")


def _as_message(item) -> dict:
    """把消息池条目归一成 {"type": "text", ...} 或 {"type": "sticker", ...}。"""
    if isinstance(item, dict):
        typ = str(item.get("type") or "").strip().lower()
        name = str(item.get("name") or "").strip()
        if typ == "sticker" or (name and not str(item.get("text") or "").strip()):
            if name:
                return {"type": "sticker", "name": name}
        text = str(item.get("text") or "").strip()
        if text:
            return {"type": "text", "text": text}
        return {"type": "text", "text": "在"}
    text = str(item or "").strip()
    return {"type": "text", "text": text or "在"}


class DouyinWorker(Worker):
    name = "douyin"

    def _today(self) -> str:
        """当天日期（按配置时区），与调度层 claim 的 day 同源。

        读配置只为拿 timezone；配置不可读时退回容器 TZ/北京时间，
        最坏情况只影响跨日边界那一刻选到哪条内容，不影响发送幂等。
        """
        try:
            from core.config import load_config

            tz = get_tz(load_config().get("timezone"))
        except Exception:  # noqa: BLE001
            tz = get_tz()
        return day_key(now_in(tz))

    def _pick_message(self, target: Target) -> dict:
        """决定这个 target 发什么。优先级：payload.sticker > payload.text > 消息池。

        池子多条时按天随机：种子 = target.id + 当天日期——同一目标同一天
        重发内容一致（回读比对、失败重试不换内容），跨天才换一条。比旧版
        按 hash(target.id) 永久固定同一条更难被识别为机器发送（2026-12-18）。
        """
        payload = target.payload or {}
        sticker = str(payload.get("sticker") or "").strip()
        if sticker:
            return {"type": "sticker", "name": sticker}
        text = payload.get("text")
        if text and str(text).strip():
            return {"type": "text", "text": str(text)}
        pool = self.options.get("messages") or DEFAULT_MESSAGES
        if not isinstance(pool, list) or not pool:
            pool = list(DEFAULT_MESSAGES)
        if len(pool) == 1:
            return _as_message(pool[0])
        seed = f"{target.id}:{self._today()}"
        return _as_message(random.Random(seed).choice(pool))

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

        # 群聊目标（payload.group）：只求每天发一条保活跃，群不计火花——
        # 跳过 before/after 两次火花扫描（省两轮会话列表滚动），文案也不提火花
        is_group = bool((target.payload or {}).get("group"))
        msg = self._pick_message(target)
        before = None
        after = None
        try:
            # headless 必须为 False：无头模式会被安全 SDK 识别，私信页不可用
            with open_browser(account.id, headless=False) as ctx:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                # 表情面板缩略图是网络图片：图片拦截（默认开）下面板全是
                # 裂图，点表情发不出去（2026-12-11 NAS 实锤，7 连败 +
                # 截图缩略图全裂）。文字通道用不到图片，维持拦截省渲染内存。
                state = client.open_im(
                    page, block_images=(msg["type"] != "sticker"))
                if state.state != "logged_in":
                    return SendResult(False, "none", f"登录态不可用：{state.detail}")

                if not is_group:
                    before = client.read_streak(page, friend)
                if msg["type"] == "sticker":
                    log.info("目标 %s 发送原生表情「%s」", friend, msg["name"])
                    ok, evidence, detail = client.send_sticker(
                        page, friend, msg["name"], loose_title=is_group)
                else:
                    ok, evidence, detail = client.send_message(
                        page, friend, msg["text"], loose_title=is_group)
                if not ok:
                    return SendResult(False, evidence, detail)

                if is_group:
                    return SendResult(
                        True, evidence,
                        f"{detail}；群聊目标每天发一条保活跃（群不计火花）")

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
