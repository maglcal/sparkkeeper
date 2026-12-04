"""FastAPI 控制台：状态、配置只读视图、历史、手动触发。

鉴权：设置 SPARKFLOW_UI_TOKEN 后所有 API 需 Bearer；未设置时只信任内网来源。
为什么不是只信任回环：容器发布端口后，请求经过 docker 网关进来，来源是
172.17.0.1 这类内网地址而不是 127.0.0.1，只放行回环会让控制台整站 401
（飞牛上装包后就是这个表现）。
config.json 以只读挂载为主，接口不提供在线写配置，避免凭据与状态被 web 层污染。
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import threading
import time
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from core.config import load_config
from core.dispatcher import run_tasks
from core.state import StateStore
from utils.logging import get_logger

log = get_logger("webui")
app = FastAPI(title="sparkflow-nas", version="0.1.0")

# 火花抓取是长任务（起浏览器+滚动，30s~2min）。同步 HTTP 会被中间网络层
# 重置（前端报 Failed to fetch），改成：POST 起任务立即返回 jobId，前端轮询。
_streak_jobs: dict[str, dict] = {}
_streak_jobs_lock = threading.Lock()


def _run_streak_job(job_id: str, account_id: str) -> None:
    """后台线程：真正跑一次浏览器抓取，结果写回 _streak_jobs[job_id]。"""
    from core.douyin import client
    from core.douyin.session import open_browser

    job = _streak_jobs[job_id]
    try:
        with open_browser(account_id, headless=False) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            state = client.open_im(page)
            if state.state != "logged_in":
                job.update(status="error", error="need_login", detail=state.detail)
                return
            job["detail"] = "已登录，正在滚动抓取全部会话…"
            rows = client.collect_all_conversations(page)
        job.update(
            status="done",
            conversations=[
                {"name": r["name"], "days": r["streak"].days, "lit": r["streak"].lit}
                for r in rows
            ],
        )
        log.info("火花抓取完成 job=%s 会话数=%d", job_id, len(rows))
    except Exception as exc:  # noqa: BLE001
        log.exception("火花抓取失败 job=%s", job_id)
        job.update(status="error", error=type(exc).__name__, detail=str(exc))
    finally:
        job["finishedAt"] = time.time()
BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")
app.mount("/static", StaticFiles(directory=STATIC), name="static")

# 未配置 token 时信任的来源：回环 + 私网 + 容器网桥 + IPv6 本地
TRUSTED_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _trusted_host(host: str | None) -> bool:
    if not host:
        return False
    # 兼容 IPv4-mapped IPv6，如 ::ffff:172.17.0.1
    if host.startswith("::ffff:"):
        host = host[7:]
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_NETS)


def _authorized(request: Request) -> bool:
    token = os.getenv("SPARKFLOW_UI_TOKEN", "").strip()
    if not token:
        # 想从公网访问就必须设 token，否则就该挂到反向代理/内网里
        return request.client is not None and _trusted_host(request.client.host)
    auth = request.headers.get("authorization", "")
    return auth == f"Bearer {token}"


def _guard(request: Request) -> None:
    if not _authorized(request):
        raise HTTPException(status_code=401, detail="未授权")


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/api/status")
def status(request: Request):
    _guard(request)
    config = load_config()
    accounts = [
        {
            "id": a.get("id", ""),
            "label": a.get("label", ""),
            "worker": a.get("worker", "noop"),
            "enabled": a.get("enabled", True),
            "targets": len(a.get("targets") or []),
        }
        for a in config["accounts"]
    ]
    return {
        "app": config.get("appName", "sparkflow-nas"),
        "timezone": config.get("timezone", "Asia/Shanghai"),
        "dispatchEnabled": config["dispatch"].get("enabled", True),
        "accounts": len(accounts),
        "accountList": accounts,
        "targets": len(config["targets"]),
    }


@app.get("/api/scheduler")
def scheduler_status(request: Request):
    """定时器心跳与当前调度配置，用于排查「页面正常但定时不触发」。"""
    _guard(request)
    from core.scheduler_status import read_heartbeat
    from utils.timeutil import get_tz, now_in

    config = load_config()
    hb = read_heartbeat()
    now = now_in(get_tz(config.get("timezone")))
    age = None
    alive = False
    if hb:
        try:
            age = max(0.0, time.time() - float(hb.get("updatedAt") or 0))
            alive = age <= 180
        except (TypeError, ValueError):
            pass
    return {
        "serverNow": now.isoformat(timespec="seconds"),
        "timezone": config.get("timezone", "Asia/Shanghai"),
        "dispatchEnabled": bool(config["dispatch"].get("enabled", True)),
        "dailyTime": config["dispatch"].get("dailyTime", "09:00"),
        "alive": alive,
        "heartbeatAgeSeconds": round(age, 1) if age is not None else None,
        "heartbeat": hb,
    }


@app.post("/api/accounts")
async def create_account(request: Request):
    """新建一个抖音账号。

    配置里没有任何抖音账号时（旧版遗留配置），页面除了提示「配置里没有抖音
    账号」外没法自救，必须进容器改 JSON。这里给一个最小入口：只建账号骨架，
    好友与发送内容仍走设置卡片，避免一次写太多字段出错。
    """
    _guard(request)
    from core.config import save_config

    config = load_config()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    label = str((body or {}).get("label") or "").strip() or "抖音主号"

    workers = config.setdefault("workers", {})
    if "douyin" not in workers:
        workers["douyin"] = {"enabled": True, "messages": ["在"]}

    used = {a.get("id") for a in config["accounts"] if isinstance(a, dict)}
    seed = hashlib.md5(f"{label}{time.time()}".encode("utf-8")).hexdigest()[:8]
    aid, n = f"douyin-{seed}", 2
    while aid in used:
        aid, n = f"douyin-{seed}-{n}", n + 1

    config["accounts"].append(
        {
            "id": aid,
            "label": label,
            "enabled": True,
            "worker": "douyin",
            "targets": [],
        }
    )
    save_config(config)
    log.info("新建抖音账号 id=%s label=%s", aid, label)
    return {"ok": True, "id": aid, "label": label}


def _account_or_404(config: dict, account_id: str) -> dict:
    acc = next((a for a in config["accounts"] if a.get("id") == account_id), None)
    if acc is None:
        raise HTTPException(status_code=404, detail=f"配置里没有账号 {account_id}")
    return acc


@app.delete("/api/accounts/{account_id}")
async def delete_account(account_id: str, request: Request):
    """删除账号，同时清掉只被它引用的目标好友（避免孤儿目标每天被调度跳过）。"""
    _guard(request)
    from core.config import save_config

    config = load_config()
    acc = _account_or_404(config, account_id)
    if acc.get("worker") == "douyin" and account_id == "douyin-main":
        # 允许删除，但没有抖音账号时控制台没法登录，提示交给前端确认框
        pass
    config["accounts"] = [a for a in config["accounts"] if a.get("id") != account_id]

    removed_targets: list[str] = []
    other_refs = {
        t for a in config["accounts"] if isinstance(a, dict)
        for t in (a.get("targets") or [])
    }
    kept: list[dict] = []
    for t in config["targets"]:
        if isinstance(t, dict) and t.get("id") not in other_refs:
            removed_targets.append(str(t.get("id")))
            continue
        kept.append(t)
    config["targets"] = kept

    save_config(config)
    log.info("删除账号 id=%s，随之移除目标 %s", account_id, removed_targets)
    return {"ok": True, "id": account_id, "removedTargets": removed_targets}


def _targets_of(config: dict, account_id: str) -> list[dict]:
    """账号当前选中的目标好友视图（含单人自定义内容）。"""
    acc = _account_or_404(config, account_id)
    by_id = {t.get("id"): t for t in config["targets"] if isinstance(t, dict)}
    out = []
    for tid in acc.get("targets") or []:
        t = by_id.get(tid)
        if not t:
            continue
        payload = t.get("payload") or {}
        out.append(
            {
                "id": t["id"],
                "friend": str(payload.get("friend") or t.get("label") or ""),
                "text": str(payload.get("text") or ""),
                "enabled": bool(t.get("enabled", True)),
            }
        )
    return out


@app.get("/api/settings/{account_id}")
def get_settings(request: Request, account_id: str):
    """读取账号的完整自动续火花设置；缺配置时给出明确提示。"""
    _guard(request)
    config = load_config()
    acc = _account_or_404(config, account_id)
    msgs = (config.get("workers", {}).get("douyin", {}).get("messages")) or []
    default_text = str(msgs[0]) if isinstance(msgs, (list, tuple)) and msgs else (
        str(msgs) if msgs else "在"
    )
    from core.douyin.session import profile_ready

    logged_in = profile_ready(account_id)
    targets = _targets_of(config, account_id)
    warnings: list[str] = []
    if not logged_in:
        warnings.append("该账号尚未扫码登录，请先登录")
    if not targets:
        warnings.append("尚未选择要续火花的好友，请在下方勾选")
    elif all(not t["enabled"] for t in targets):
        warnings.append("所选好友全部处于停用状态，不会发送")
    if not acc.get("enabled", True):
        warnings.append("自动续火花当前已关闭")
    if not default_text.strip():
        warnings.append("发送内容为空，将以默认值「在」发送")

    from utils.timeutil import parse_daily_time
    dh, dm = parse_daily_time(config["dispatch"].get("dailyTime"))

    return {
        "account": {
            "id": acc["id"],
            "label": acc.get("label", acc["id"]),
            "enabled": bool(acc.get("enabled", True)),
            "loggedIn": logged_in,
        },
        "dispatchEnabled": bool(config["dispatch"].get("enabled", True)),
        "schedule": {
            "dailyTime": f"{dh:02d}:{dm:02d}",
        },
        "defaultText": default_text,
        "targets": targets,
        "warnings": warnings,
    }


@app.post("/api/settings/{account_id}")
async def save_settings(request: Request, account_id: str):
    """保存账号的自动续火花设置：开关、时间规则、默认内容、目标好友。"""
    _guard(request)
    from core.config import save_config

    config = load_config()
    _account_or_404(config, account_id)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")

    # 保留其他账号引用的目标定义，避免保存本账号时误删别人的配置
    other_ids: set[str] = set()
    for a in config["accounts"]:
        if a.get("id") != account_id:
            other_ids.update(a.get("targets") or [])
    kept = [t for t in config["targets"] if isinstance(t, dict) and t.get("id") in other_ids]

    # 重建本账号目标。id 用好友名哈希，保证同名好友 id 稳定、历史连续
    new_targets: list[dict] = []
    new_ids: list[str] = []
    seen: set[str] = set()
    for item in body.get("targets") or []:
        if not isinstance(item, dict):
            continue
        friend = str(item.get("friend") or "").strip()
        if not friend or friend in seen:
            continue
        seen.add(friend)
        tid = "dy-" + hashlib.md5(friend.encode("utf-8")).hexdigest()[:10]
        text = str(item.get("text") or "").strip()
        new_targets.append(
            {
                "id": tid,
                "label": friend,
                "enabled": True,
                "payload": {"friend": friend, "text": text},
            }
        )
        new_ids.append(tid)
    config["targets"] = kept + new_targets

    acc = _account_or_404(config, account_id)
    acc["targets"] = new_ids
    acc["enabled"] = bool(body.get("enabled", False))
    # 总闸常开，由账号级开关控制；避免关一个账号把全局调度也停了
    config["dispatch"]["enabled"] = True

    # 每天一个发送时间点；续火花一天一条，不需时间窗口/间隔
    from utils.timeutil import parse_daily_time
    dh, dm = parse_daily_time(body.get("dailyTime"))
    daily_time = f"{dh:02d}:{dm:02d}"
    config["dispatch"]["dailyTime"] = daily_time
    # maxAttemptsPerDay 不在这里写死：失败重试上限由 _migrate/ensure_config
    # 统一保底为 3（sent/needs_verification 仍按天去重），设置页写 1 会让
    # 配置文件与运行时语义打架（2026-12-04 现场排查）。
    config["dispatch"].pop("window", None)  # 清掉旧版窗口字段

    default_text = str(body.get("defaultText") or "").strip() or "在"
    dw = config.setdefault("workers", {}).setdefault("douyin", {})
    dw["messages"] = [default_text]

    save_config(config)
    log.info("设置已保存 account=%s enabled=%s 目标=%d 每天发送时间=%s",
             account_id, acc["enabled"], len(new_ids), daily_time)
    return {
        "ok": True,
        "accountId": account_id,
        "enabled": acc["enabled"],
        "targetCount": len(new_ids),
        "schedule": {"dailyTime": daily_time},
        "defaultText": default_text,
        "note": f"设置已保存，每天 {daily_time} 自动给每位好友发一条；当天已发过不会重复",
    }


def _mask_secret(value: str) -> str:
    value = str(value or "")
    if not value:
        return ""
    if len(value) <= 6:
        return "•" * len(value)
    return value[:3] + "•" * max(3, len(value) - 6) + value[-3:]


@app.get("/api/notifications")
def get_notifications(request: Request):
    _guard(request)
    config = load_config()
    n = config.get("notifications") or {}
    channels = n.get("channels") or {}
    bark = channels.get("bark") or {}
    webhook = channels.get("webhook") or {}
    bark_key = str(bark.get("deviceKey") or "")
    webhook_url = str(webhook.get("url") or "")
    return {
        "enabled": bool(n.get("enabled", False)),
        "events": list(n.get("events") or []),
        "bark": {
            "enabled": bool(bark.get("enabled", False)),
            "baseUrl": str(bark.get("baseUrl") or ""),
            "deviceKeyMasked": _mask_secret(bark_key),
            "hasDeviceKey": bool(bark_key),
            "group": str(bark.get("group") or "sparkkeeper"),
            "level": str(bark.get("level") or "active"),
        },
        "webhook": {
            "enabled": bool(webhook.get("enabled", False)),
            "urlMasked": _mask_secret(webhook_url),
            "hasUrl": bool(webhook_url),
        },
    }


@app.post("/api/notifications")
async def save_notifications(request: Request):
    _guard(request)
    from core.config import save_config

    config = load_config()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")

    n = config.setdefault("notifications", {})
    channels = n.setdefault("channels", {})
    bark = channels.setdefault("bark", {})
    webhook = channels.setdefault("webhook", {})
    n["enabled"] = bool(body.get("enabled", False))
    allowed_events = {"task.completed", "task.failed", "patrol.failed", "daily.summary"}
    n["events"] = [e for e in (body.get("events") or []) if e in allowed_events]

    bark["enabled"] = bool((body.get("bark") or {}).get("enabled", False))
    bark["baseUrl"] = str((body.get("bark") or {}).get("baseUrl") or "").strip()
    bark["group"] = str((body.get("bark") or {}).get("group") or "sparkkeeper").strip()
    bark["level"] = str((body.get("bark") or {}).get("level") or "active").strip()
    new_key = str((body.get("bark") or {}).get("deviceKey") or "").strip()
    if new_key and "•" not in new_key:
        bark["deviceKey"] = new_key

    webhook["enabled"] = bool((body.get("webhook") or {}).get("enabled", False))
    new_url = str((body.get("webhook") or {}).get("url") or "").strip()
    if new_url and "•" not in new_url:
        webhook["url"] = new_url

    save_config(config)
    log.info("通知设置已保存 enabled=%s events=%s", n["enabled"], n["events"])
    return {"ok": True, "note": "通知设置已保存"}


@app.post("/api/notifications/test")
def test_notification(request: Request):
    _guard(request)
    from core.notifications import notify

    config = load_config()
    if not (config.get("notifications") or {}).get("enabled"):
        raise HTTPException(status_code=400, detail="请先启用通知并保存")
    ok = notify(config, "task.completed", "火花管家测试通知：如果你收到这条消息，说明通知通道已配置成功。")
    return {"ok": ok, "detail": "发送成功" if ok else "发送失败，请检查地址/密钥或查看日志"}


@app.get("/api/history")
def history(request: Request, day: str | None = None, limit: int = 50):
    _guard(request)
    return StateStore().history(day=day, limit=max(1, min(limit, 200)))


# ---------------------------------------------------------------- 运行日志（前台可读）
# 目标：普通用户在页面上就能看到"程序在干什么"，不用进容器翻日志。
# 原始日志是给开发排障用的，信息过载且全是技术黑话；这里只挑几类用户关心的事件，
# 翻成大白话。日志由 cron 与 Web 两个进程共用同一文件，直接读尾部即可，
# 不需要跨进程队列。
_LOG_RE = re.compile(
    r"^(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (?P<level>[A-Z]+) \[(?P<name>[^\]]+)\] (?P<msg>.*)$"
)
# 只想让用户看到的事件。键是 logger 名，值是消息前缀匹配规则。
_LOG_KEEP = (
    ("cron", ("已到每天发送时间",)),
    ("scheduler", ("调度完成", "dispatch.enabled=false")),
    ("webui", ("设置已保存", "火花抓取完成")),
    ("douyin.session", ("启动浏览器",)),
    ("douyin.client", ("私信浮层状态", "打开会话", "已发送给", "已回车发送")),
)


def _humanize_log(name: str, msg: str) -> str | None:
    """把技术日志翻成给用户看的一句话；不关心的返回 None。"""
    keep = next((prefixes for n, prefixes in _LOG_KEEP if n == name or name.endswith("." + n)), None)
    if keep is None or not any(msg.startswith(p) for p in keep):
        return None

    if msg.startswith("已到每天发送时间"):
        return "⏰ 到点，检查今天要不要发"
    if msg.startswith("调度完成"):
        # 把 [{...}] 里的关键数字抠出来，避免整坨 dict 糊到用户脸上
        try:
            items = re.findall(
                r"\{'account_id': '([^']*)'[^}]*?'skipped': (\d+), 'sent': (\d+), 'failed': (\d+), 'uncertain': (\d+)",
                msg,
            )
            parts = []
            for acc, skipped, sent, failed, uncertain in items:
                bits = []
                if int(sent):
                    bits.append(f"发出 {sent} 条")
                if int(failed):
                    bits.append(f"失败 {failed} 条")
                if int(uncertain):
                    bits.append(f"待确认 {uncertain} 条")
                if int(skipped):
                    bits.append(f"跳过 {skipped} 个（今天已处理过）")
                parts.append(f"{acc}：" + ("、".join(bits) if bits else "无事可做"))
            if parts:
                return "✅ " + "；".join(parts)
        except Exception:  # noqa: BLE001
            pass
        return "✅ 本轮检查完成"
    if msg.startswith("dispatch.enabled=false"):
        return None  # 总闸关闭的跳过太吵，且不 actionable
    if msg.startswith("设置已保存"):
        return "⚙️ " + msg.replace("设置已保存 ", "设置已更新：").replace("每天发送时间=", "每天 ")
    if msg.startswith("火花抓取完成"):
        m = re.search(r"会话数=(\d+)", msg)
        return f"🔄 火花状态已刷新，共 {m.group(1)} 个会话" if m else "🔄 火花状态已刷新"
    if msg.startswith("启动浏览器"):
        return None  # 启动浏览器是内部动作，用户不关心
    if msg.startswith("私信浮层状态"):
        m = re.search(r"会话列表可见（(\d+) 项）", msg)
        return f"🔗 已登录，看到 {m.group(1)} 个会话" if m else "🔗 已登录抖音"
    if msg.startswith("打开会话"):
        return "💬 " + msg.replace("打开会话：", "正在给 ")
    if msg.startswith("已回车发送"):
        return None  # 中间态，等"已发送给"确认即可
    if msg.startswith("已发送给"):
        return "✅ " + msg
    return None


@app.get("/api/logs")
def logs(request: Request, limit: int = 30):
    """最近的运行日志（已翻成大白话、已过滤噪音）。limit 1~100。"""
    _guard(request)
    log_dir = os.getenv("SPARKFLOW_LOG_DIR", "").strip()
    path = os.path.join(log_dir, "sparkflow.log") if log_dir else ""
    if not path or not os.path.isfile(path):
        return []
    n = max(1, min(limit, 100))
    try:
        # 从尾部读，避免日志很大时全量加载。多读一些再过滤，确保能凑够 n 条。
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 512 * 1024))  # 最多回看 512KB
            lines = f.readlines()
    except OSError:
        return []

    out: list[dict] = []
    for line in reversed(lines):
        m = _LOG_RE.match(line.strip())
        if not m:
            continue
        human = _humanize_log(m.group("name"), m.group("msg"))
        if human is None:
            continue
        # 到点轮询/跳过是每分钟重复的刷屏事件。连续同文只留一条，
        # 用 count 标出重复次数，避免把真正有用的发送记录挤出列表。
        # out 是时间倒序（新→旧），所以跟 out[0] 比就是跟"更新的一条"比。
        if out and out[0]["text"] == human:
            out[0]["count"] = out[0].get("count", 1) + 1
            continue
        out.append({
            "time": m.group("ts")[5:16],  # MM-DD HH:MM:SS，省掉年份
            "level": m.group("level"),
            "text": human,
            "count": 1,
        })
        if len(out) >= n:
            break
    return out


@app.post("/api/run")
def trigger(request: Request, force: bool = False):
    _guard(request)
    config = load_config()
    try:
        outcomes = run_tasks(config, force=force)
    except Exception as exc:
        log.exception("手动触发失败")
        return JSONResponse(status_code=500, content={"error": type(exc).__name__})
    return {"outcomes": outcomes}


# ---------------------------------------------------------------- 抖音登录

@app.post("/api/douyin/login/{account_id}")
def douyin_login(request: Request, account_id: str, force: bool = False):
    """后台起浏览器等扫码，立即返回 token，前端轮询状态。

    force=true 会把还没结束的上一轮（含卡在二次验证里的）取消掉重来。
    """
    _guard(request)
    from core.douyin.login import start_login

    sess = start_login(account_id, force=force)
    return sess.snapshot()


@app.get("/api/douyin/login/status/{token}")
def douyin_login_status(request: Request, token: str):
    _guard(request)
    from core.douyin.login import get_session

    sess = get_session(token)
    if sess is None:
        raise HTTPException(status_code=404, detail="登录会话不存在")
    return sess.snapshot()


@app.get("/api/douyin/login/qr/{token}")
def douyin_login_qr(request: Request, token: str):
    _guard(request)
    from core.douyin.login import get_session

    sess = get_session(token)
    if sess is None or not sess.qr_path.exists():
        raise HTTPException(status_code=404, detail="二维码还没生成")
    return FileResponse(str(sess.qr_path), media_type="image/png")


@app.get("/api/douyin/login/screen/{token}")
def douyin_login_screen(request: Request, token: str):
    """二次验证阶段的实时画面（JPEG，约 2 秒一张）。

    Xvfb 里的浏览器用户看不见，只能把画面推出来，让用户知道卡在哪一步。
    """
    _guard(request)
    from core.douyin.login import get_session

    sess = get_session(token)
    if sess is None or not sess.screen_path.exists():
        raise HTTPException(status_code=404, detail="还没有验证画面")
    return FileResponse(str(sess.screen_path), media_type="image/jpeg")


@app.post("/api/douyin/login/code/{token}")
async def douyin_login_code(request: Request, token: str):
    """把用户收到的验证码交给浏览器线程代填。

    这里只做"代为输入"，验证本身仍由平台与账号主人完成，不做任何绕过。
    """
    _guard(request)
    from core.douyin.login import get_session

    sess = get_session(token)
    if sess is None:
        raise HTTPException(status_code=404, detail="登录会话不存在")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    code = str(body.get("code") or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="验证码不能为空")
    accepted = sess.submit_verify_code(code)
    return {"accepted": accepted, "state": sess.state, "detail": sess.detail}


@app.post("/api/douyin/login/sms/{token}")
def douyin_login_sms(request: Request, token: str):
    """手动请求代点「短信验证码」选项（自动代点失败时的兜底按钮）。

    只置标志，由浏览器线程在 verify 轮询里执行真正的点击（sync API 非线程安全）。
    """
    _guard(request)
    from core.douyin.login import get_session

    sess = get_session(token)
    if sess is None:
        raise HTTPException(status_code=404, detail="登录会话不存在")
    accepted = sess.request_sms()
    return {"accepted": accepted, "state": sess.state, "detail": sess.detail}


@app.get("/api/douyin/session/{account_id}")
def douyin_session(request: Request, account_id: str):
    """只读检查账号登录态；会真的起一次浏览器，别频繁调。

    loggedIn 为 null 表示浏览器正被扫码占用、这次没查成，不是"未登录"。
    """
    _guard(request)
    from core.douyin.login import logged_in

    state = logged_in(account_id)
    return {"accountId": account_id, "loggedIn": state, "busy": state is None}


@app.get("/api/douyin/login/current/{account_id}")
def douyin_login_current(request: Request, account_id: str):
    """该账号最近的登录会话快照；没有则 state=none。排查时不用猜 token。"""
    _guard(request)
    from core.douyin.login import latest_for

    sess = latest_for(account_id)
    return sess.snapshot() if sess else {"state": "none"}


@app.get("/api/douyin/display")
def douyin_display(request: Request):
    """虚拟显示状态：排查"浏览器起不来 / 二维码不显示"时先看这个。"""
    _guard(request)
    from core.douyin.display import display_status

    return display_status()


@app.post("/api/douyin/streaks/{account_id}/start")
def douyin_streaks_start(request: Request, account_id: str):
    """启动一次火花抓取，立即返回 jobId。前端拿 jobId 轮询 /job 接口。

    同步长请求会被中间网络层重置（前端 Failed to fetch），必须异步化。
    """
    _guard(request)
    with _streak_jobs_lock:
        # 同一账号已有在跑的任务就复用，避免重复起浏览器抢 profile
        running = next(
            (
                jid for jid, job in _streak_jobs.items()
                if job.get("accountId") == account_id
                and job.get("status") in ("pending", "running")
                and time.time() - job.get("startedAt", 0) < 300
            ),
            None,
        )
        if running:
            return {"jobId": running, "status": "running"}
        job_id = uuid.uuid4().hex[:12]
        _streak_jobs[job_id] = {
            "accountId": account_id,
            "status": "pending",
            "detail": "正在启动浏览器…",
            "startedAt": time.time(),
        }
    threading.Thread(
        target=_run_streak_job, args=(job_id, account_id), daemon=True
    ).start()
    return {"jobId": job_id, "status": "pending"}


@app.get("/api/douyin/streaks/job/{job_id}")
def douyin_streaks_job(request: Request, job_id: str):
    """轮询火花抓取任务状态：running → done / error。"""
    _guard(request)
    with _streak_jobs_lock:
        job = _streak_jobs.get(job_id)
        if not job:
            return JSONResponse(status_code=404, content={"error": "job_not_found"})
        return dict(job)


@app.get("/api/douyin/streaks/{account_id}")
def douyin_streaks(request: Request, account_id: str):
    """兼容旧接口：同步抓取（长请求，可能被网络层重置）。前端已改用异步。"""
    _guard(request)
    from core.douyin import client
    from core.douyin.session import open_browser

    try:
        with open_browser(account_id, headless=False) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            state = client.open_im(page)
            if state.state != "logged_in":
                return JSONResponse(
                    status_code=409,
                    content={"error": "need_login", "detail": state.detail},
                )
            rows = client.collect_all_conversations(page)
    except Exception as exc:  # noqa: BLE001
        log.exception("读取火花状态失败")
        return JSONResponse(
            status_code=500, content={"error": type(exc).__name__, "detail": str(exc)}
        )

    return {
        "accountId": account_id,
        "conversations": [
            {"name": r["name"], "days": r["streak"].days, "lit": r["streak"].lit}
            for r in rows
        ],
    }


@app.post("/api/douyin/send")
async def douyin_send(request: Request):
    """立即给某个好友发一条，用于接入后的连通性验证。"""
    _guard(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    account_id = str(body.get("accountId") or "").strip()
    friend = str(body.get("friend") or "").strip()
    text = str(body.get("text") or "").strip() or "1"
    if not account_id or not friend:
        raise HTTPException(status_code=400, detail="需要 accountId 与 friend")

    import asyncio

    def _do_send() -> dict:
        # 同步 Playwright 不能跑在 asyncio 事件循环里，否则报
        # "Sync API inside the asyncio loop"。丢到工作线程执行即可。
        from core.models import Account, Target
        from core.workers.douyin_worker import DouyinWorker

        worker = DouyinWorker(options={})
        result = worker.send(
            Account(id=account_id, label=account_id, worker="douyin"),
            Target(id="manual", label=friend, payload={"friend": friend, "text": text}),
        )
        return {"ok": result.ok, "evidence": result.evidence, "detail": result.detail}

    return await asyncio.to_thread(_do_send)


def run_web_app(host: str = "0.0.0.0", port: int = 8787) -> None:
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")
