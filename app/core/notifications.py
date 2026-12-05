"""结果通知通道：Bark / 通用 Webhook。

- Bark：走 V2 REST API，POST {base}/push，body 带 device_key/title/body。
  公共服务 base=https://api.day.app，自建服务填自己的地址。
- 通用 Webhook：POST {url}，body 为 {"event":..., "text":...}。

凭据读取顺序：环境变量 > secrets.json（0600，不进 config.json）> 配置里的旧值。
旧值只作为兼容兜底存在，容器启动时 ensure_config 会把它搬进 secrets.json 并删掉。
日志只打印通道名与结果，不打印地址、key 或正文。
"""
from __future__ import annotations

import httpx

from core import secrets
from core.config import env_secret
from utils.logging import get_logger

log = get_logger("notify")

EVENT_TITLES = {
    "task.failed": "任务失败",
    "patrol.failed": "巡查异常",
    "task.completed": "任务完成",
    "daily.summary": "每日汇总",
}


def _post(url: str, payload: dict) -> bool:
    try:
        resp = httpx.post(url, json=payload, timeout=10.0)
        return 200 <= resp.status_code < 300
    except httpx.HTTPError as exc:
        log.warning("通知请求失败：%s", type(exc).__name__)
        return False


def _setting(channel: dict, key: str, env_name: str, channel_name: str) -> str:
    """环境变量优先，其次 secrets.json，最后才用配置里的旧值（兼容老版本）。"""
    return (
        env_secret(env_name)
        or secrets.get(channel_name, key)
        or str(channel.get(key) or "").strip()
    )


def _send_webhook(channel: dict, event: str, text: str) -> bool:
    url = _setting(channel, "url", channel.get("urlEnv", "SPARKFLOW_NOTIFY_WEBHOOK_URL"), "webhook")
    if not url:
        log.warning("webhook 通道已启用但未配置 URL 环境变量，跳过")
        return False
    if not url.startswith(("http://", "https://")):
        log.warning("webhook URL 格式非法（需 http:// 或 https://），跳过")
        return False
    return _post(url, {"event": event, "text": text})


def _send_bark(channel: dict, event: str, text: str) -> bool:
    """Bark V2：POST {base}/push，key 放 body，兼容公共服务与自建服务。"""
    base = _setting(channel, "baseUrl", channel.get("baseUrlEnv", "SPARKFLOW_BARK_BASE_URL"), "bark")
    key = _setting(channel, "deviceKey", channel.get("deviceKeyEnv", "SPARKFLOW_BARK_DEVICE_KEY"), "bark")
    if not base or not key:
        log.warning("Bark 通道已启用但未配置 base URL 或 device key 环境变量，跳过")
        return False
    base = base.rstrip("/")
    if not base.startswith(("http://", "https://")):
        log.warning("Bark base URL 格式非法（需 http:// 或 https://），跳过")
        return False
    payload: dict[str, object] = {
        "title": channel.get("title", EVENT_TITLES.get(event, "sparkflow-nas")),
        "body": text,
        "device_key": key,
        "group": channel.get("group", "sparkflow"),
    }
    if channel.get("level"):
        payload["level"] = channel["level"]
    if channel.get("sound"):
        payload["sound"] = channel["sound"]
    if channel.get("icon"):
        payload["icon"] = channel["icon"]
    return _post(f"{base}/push", payload)


_SENDERS = {"bark": _send_bark, "webhook": _send_webhook}


def notify(config: dict, event: str, text: str) -> bool:
    """向所有启用且订阅该事件的通道推送；任一通道成功即返回 True。"""
    n = config.get("notifications", {})
    if not n.get("enabled"):
        return False
    if event not in n.get("events", []):
        return False

    any_ok = False
    for name, channel in n.get("channels", {}).items():
        if not isinstance(channel, dict) or not channel.get("enabled"):
            continue
        sender = _SENDERS.get(name)
        if sender is None:
            log.warning("未知通知通道：%s，跳过", name)
            continue
        ok = sender(channel, event, text)
        log.info("通知通道 %s 事件 %s 发送%s", name, event, "成功" if ok else "失败")
        any_ok = any_ok or ok
    return any_ok
