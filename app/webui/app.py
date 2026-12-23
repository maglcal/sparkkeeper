"""FastAPI 控制台：状态、配置只读视图、历史、手动触发。

鉴权分两种模式：
1. 飞牛统一网关模式（SPARKFLOW_GATEWAY_MODE=1）：只接受网关注入的
   X-Trim-Userid / X-Trim-Isadmin / X-Trim-Username，且仅管理员可用。
   该模式只监听 Unix Socket，不发布 TCP 端口，客户端无法伪造网关头。
2. 独立部署模式：必须设置 SPARKFLOW_UI_TOKEN，支持 Bearer 或登录 cookie。
   不再把私网 IP 当作身份凭证；未配置令牌时所有请求一律拒绝。
   浏览器首次带 ?token=xxx 打开首页会换到一个 HttpOnly cookie（SameSite=Lax），
   之后页面里的接口与二维码图片都靠 cookie 自动带上；脚本/curl 用 Authorization。

另外，所有写操作都要求同源：浏览器跨站发起的 POST 一定带 Origin，与 Host 不符
即 403（网关模式下改用 Sec-Fetch-Site，网关会改写 Host，详见 _same_origin）。
这一条与"内网即信任"无关 —— 局域网里任何网页都能往控制台发 text/plain 的简单请求
（不受预检拦截），只靠 IP 判断挡不住 CSRF。

config.json 以只读挂载为主，接口不提供在线写配置，避免凭据与状态被 web 层污染。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from core.config import load_config
from core.dispatcher import run_tasks
from core.state import StateStore
from utils.logging import get_logger

log = get_logger("webui")

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read_version() -> str:
    """版本号以 app/VERSION 为准（构建时随源码进镜像）。"""
    try:
        with open(os.path.join(APP_ROOT, "VERSION"), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """进程启动时补计统计事件（install / update）并拉起静默上报线程。"""
    from core import stats

    stats.on_startup()
    yield


app = FastAPI(title="sparkflow-nas", version=_read_version() or "0.0.0", lifespan=_lifespan)

# 火花抓取是长任务（起浏览器+滚动，30s~2min）。同步 HTTP 会被中间网络层
# 重置（前端报 Failed to fetch），改成：POST 起任务立即返回 jobId，前端轮询。
_streak_jobs: dict[str, dict] = {}
_streak_jobs_lock = threading.Lock()
STREAK_JOB_TTL = 3600.0  # 已完成的任务保留 1 小时，供 F5 后恢复与轮询收尾


def _job_update(job_id: str, **fields) -> None:
    """统一在锁内更新任务字典：worker 线程写、接口线程读，不加锁会读到半更新状态。"""
    with _streak_jobs_lock:
        job = _streak_jobs.get(job_id)
        if job is not None:
            job.update(fields)


def _prune_streak_jobs(now: float | None = None) -> None:
    """清掉早已结束的任务，避免字典随使用无限增长（旧实现只增不减）。"""
    now = time.time() if now is None else now
    with _streak_jobs_lock:
        stale = [
            jid for jid, job in _streak_jobs.items()
            if job.get("finishedAt") and now - float(job["finishedAt"]) > STREAK_JOB_TTL
        ]
        for jid in stale:
            _streak_jobs.pop(jid, None)


_ERROR_LABELS = {
    "PermissionError": "文件权限不足",
    "FileNotFoundError": "文件不存在",
    "TimeoutError": "操作超时",
    "ConnectionError": "网络连接失败",
    "RuntimeError": "运行失败",
}


def _error_label(exc: BaseException) -> str:
    """给前端看的错误类别：技术类名换成人话，原始堆栈只留在运行日志里。"""
    name = type(exc).__name__
    return _ERROR_LABELS.get(name, name)


def _run_streak_job(job_id: str, account_id: str) -> None:
    """后台线程：真正跑一次浏览器抓取，结果写回 _streak_jobs[job_id]。"""
    from core.douyin import client
    from core.douyin.session import open_browser

    try:
        with open_browser(account_id, headless=False) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            _job_update(job_id, stage="im", detail="正在打开私信页，校验登录态…")
            state = client.open_im(page)
            if state.state != "logged_in":
                _job_update(job_id, status="error", stage="error", error="need_login", detail=state.detail)
                return
            _job_update(job_id, stage="scroll", detail="已登录，正在滚动抓取全部会话…")
            rows = client.collect_all_conversations(page)
        # 抓到的会话数偏少/昵称变数字 ID = 登录态疑似降级（2026-12-23 事故），
        # 在任务结果与运行日志里都标出来，别让用户以为什么都正常。
        degraded = client.looks_degraded(r["name"] for r in rows)
        detail = f"读取完成，共 {len(rows)} 个会话"
        if degraded:
            detail += "；数量异常偏少，登录态疑似降级，请重新扫码登录"
        _job_update(
            job_id,
            status="done",
            stage="done",
            detail=detail,
            conversations=[
                {"name": r["name"], "days": r["streak"].days, "lit": r["streak"].lit}
                for r in rows
            ],
        )
        log.info("火花抓取完成 job=%s 会话数=%d", job_id, len(rows))
        if degraded:
            log.error(
                "登录态疑似降级：本次只抓到 %d 个会话（判定线 %d），请重新扫码登录",
                len(rows), client.DEGRADED_CONVERSATION_MIN,
            )
    except Exception as exc:  # noqa: BLE001
        log.exception("火花抓取失败 job=%s", job_id)
        # 原文只进日志：Playwright 的异常常带本机路径与页面 URL，不该推到浏览器。
        # 但我们自己抛的 RuntimeError 是给人看的中文说明（如目录权限不足），要透出。
        detail = str(exc).strip() if isinstance(exc, RuntimeError) else ""
        _job_update(
            job_id, status="error", stage="error",
            error=_error_label(exc), detail=detail or "读取失败，详情见「运行日志」",
        )
    finally:
        _job_update(job_id, finishedAt=time.time())


# 「立即执行」与火花抓取是同一类长任务：起浏览器逐目标发送，几分钟量级。
# 旧实现同步等结果，请求会在中间网络层被掐断（前端只看到 Failed to fetch，
# 服务端其实还在跑），用户以为失败又点一次，就把同一天的目标重复发。
# 现在同样改成：立刻返回 jobId，前端轮询；同一时刻只允许一个执行任务，
# 重复点击直接复用正在跑的那个。
_run_jobs: dict[str, dict] = {}
_run_jobs_lock = threading.Lock()
RUN_JOB_TTL = 3600.0
# 单轮执行的最长等待：超过后把任务标记为超时并通知 worker 在下一个目标间隙收工。
# Playwright 卡在页面动作里时无法强杀线程，但前端必须能脱离「执行中…」死等。
RUN_JOB_TIMEOUT = float(os.getenv("SPARKFLOW_RUN_TIMEOUT_SECONDS", "900"))
_run_cancel_events: dict[str, threading.Event] = {}


def _run_job_update(job_id: str, **fields) -> None:
    with _run_jobs_lock:
        job = _run_jobs.get(job_id)
        if job is not None:
            job.update(fields)


def _run_job_snapshot(job_id: str) -> dict | None:
    with _run_jobs_lock:
        job = _run_jobs.get(job_id)
        return dict(job) if job else None


def _run_job_finish(job_id: str, **fields) -> None:
    """worker 收尾写终态：若轮询已先判超时，就不要把 timeout 覆盖成别的。"""
    with _run_jobs_lock:
        job = _run_jobs.get(job_id)
        if job is not None and job.get("status") == "running":
            job.update(fields)


def _prune_run_jobs(now: float | None = None) -> None:
    now = time.time() if now is None else now
    with _run_jobs_lock:
        stale = [
            jid for jid, job in _run_jobs.items()
            if job.get("finishedAt") and now - float(job["finishedAt"]) > RUN_JOB_TTL
        ]
        for jid in stale:
            _run_jobs.pop(jid, None)
            _run_cancel_events.pop(jid, None)


def _expire_run_job_if_needed(job_id: str, now: float | None = None) -> None:
    """轮询时调用：跑太久还没结束就置为 timeout，并置位取消事件。

    这样即便 worker 线程真的卡死在浏览器调用里，前端也能拿到终态并解锁按钮，
    下一个目标开始前 worker 会看到取消信号自行收工。
    """
    now = time.time() if now is None else now
    with _run_jobs_lock:
        job = _run_jobs.get(job_id)
        if job is None or job.get("status") != "running":
            return
        if now - float(job["startedAt"]) < RUN_JOB_TIMEOUT:
            return
        job["status"] = "timeout"
        job["detail"] = "执行超时，已停止后续目标；详情见「运行日志」"
        job["finishedAt"] = now
    ev = _run_cancel_events.get(job_id)
    if ev is not None:
        ev.set()
    log.warning("手动执行超时 job=%s（%.0fs）", job_id, RUN_JOB_TIMEOUT)


def _execute_run_job(job_id: str, force: bool) -> None:
    cancel_ev = _run_cancel_events.get(job_id) or threading.Event()
    try:
        config = load_config()
        outcomes = run_tasks(config, force=force, should_cancel=cancel_ev.is_set)
        if cancel_ev.is_set():
            # 被取消/超时：已完成的目标保留在结果里，但明确告诉用户这轮没跑完。
            _run_job_finish(
                job_id,
                status="cancelled",
                outcomes=outcomes,
                detail="已停止本轮执行（已发送的不回滚）",
            )
            log.info("手动执行被取消 job=%s", job_id)
        else:
            _run_job_finish(
                job_id,
                status="done",
                outcomes=outcomes,
                detail=f"完成，共处理 {len(outcomes)} 个账号",
            )
            log.info("手动执行完成 job=%s", job_id)
    except Exception as exc:  # noqa: BLE001
        # 异常原文只进服务端日志：里面可能带浏览器路径、页面 URL、甚至令牌片段，
        # 直接回给前端等于把内部细节送到浏览器。前端只需要知道"失败，去看日志"。
        log.exception("手动触发失败 job=%s", job_id)
        _run_job_finish(
            job_id, status="error", error=type(exc).__name__,
            detail="执行失败，详情见「运行日志」",
        )
    finally:
        _run_job_update(job_id, finishedAt=time.time())


BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")


class _NoCacheStatic(StaticFiles):
    """静态 CSS/JS 同样要求每次回源验证（2026-12-16 测试包六现场）。

    index.html 早就带了 no-cache（见下方 / 的 FileResponse），但 style.css/
    app.js 走 StaticFiles 默认头、没有 Cache-Control——浏览器按启发式缓存，
    升级后 HTML 是新的、CSS 还是旧的：新加的 .h2-slot 竖排规则不生效，
    刷新按钮和提示挤在同一行。带 ETag/Last-Modified，no-cache 只是每次
    回源验证（未变则 304），代价可忽略。
    """

    def file_response(self, full_path, stat_result, scope, status_code=200):
        resp = super().file_response(full_path, stat_result, scope, status_code)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", _NoCacheStatic(directory=STATIC), name="static")

AUTH_COOKIE = "sparkflow_auth"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _ui_token() -> str:
    return os.getenv("SPARKFLOW_UI_TOKEN", "").strip()


def _cookie_token(token: str) -> str:
    """cookie 里放 token 的 HMAC，而不是 token 本身：换 token 后旧 cookie 立即失效。"""
    return hmac.new(token.encode("utf-8"), b"sparkflow-ui-v1", hashlib.sha256).hexdigest()


def _gateway_mode() -> bool:
    return os.getenv("SPARKFLOW_GATEWAY_MODE", "").strip() == "1"


def _authorized(request: Request) -> bool:
    if _gateway_mode():
        # 这些头只由飞牛网关注入。网关模式不监听 TCP，外部无法直接伪造。
        uid = request.headers.get("x-trim-userid", "").strip()
        username = request.headers.get("x-trim-username", "").strip()
        is_admin = request.headers.get("x-trim-isadmin", "").strip().lower()
        # 官方文档写的是 true/false，但不同版本系统曾出现 1/0，多收几种写法免得
        # 管理员被判成非管理员、整站进不去。
        return bool(uid) and bool(username) and is_admin in ("true", "1", "yes", "on")
    token = _ui_token()
    if not token:
        # 独立部署没有默认凭据：未配置令牌时拒绝所有来源，包括回环和私网。
        return False
    auth = request.headers.get("authorization", "")
    if auth and hmac.compare_digest(auth, f"Bearer {token}"):
        return True
    cookie = request.cookies.get(AUTH_COOKIE, "")
    return bool(cookie) and hmac.compare_digest(cookie, _cookie_token(token))


def _same_origin(request: Request) -> bool:
    """写操作必须来自控制台自己。

    浏览器跨站 POST（含 form / text/plain 这类"简单请求"）一定带 Origin，
    与 Host 不符就是 CSRF；没有 Origin 的（curl、同源导航）退一步看 Sec-Fetch-Site。

    网关模式下不能拿 Origin 比 Host：飞牛网关把请求转发到 Unix Socket 时会把
    Host 改写成内部地址（只保证注入 X-Trim-* 身份头），浏览器发来的 Origin
    仍是用户真实访问地址，两边永远对不上，写操作会被全部误判成跨站。
    这时改用浏览器自带的 Sec-Fetch-Site —— 跨站 POST 必定是 cross-site，
    同源导航 / iframe / 无该头的老客户端一律放行。
    """
    headers = getattr(request, "headers", None) or {}
    site = (headers.get("sec-fetch-site") or "").lower()
    if _gateway_mode():
        return site != "cross-site"
    origin = headers.get("origin")
    if origin:
        if origin == "null":  # 沙箱 iframe / file:// 页面
            return False
        try:
            host = urlsplit(origin).netloc.lower()
        except ValueError:
            return False
        return bool(host) and host == (headers.get("host", "") or "").lower()
    return site in ("", "same-origin", "none")


def _guard(request: Request) -> None:
    if not _authorized(request):
        raise HTTPException(status_code=401, detail="未授权")
    method = getattr(request, "method", "GET")
    if method not in SAFE_METHODS and not _same_origin(request):
        raise HTTPException(status_code=403, detail="拒绝跨站请求")


_LOGIN_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>火花管家 · 需要访问令牌</title>
<style>body{font:15px/1.7 -apple-system,"PingFang SC",sans-serif;background:#1b1410;
color:#f2e7dc;display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
div{max-width:520px;padding:28px 32px;border:1px solid rgba(255,255,255,.12);border-radius:14px}
code{background:rgba(255,255,255,.08);padding:2px 6px;border-radius:5px}</style>
<div><h3 style="margin:0 0 12px">需要访问令牌</h3>
<p>这个控制台开启了访问令牌。请在地址后面加上 <code>?token=你的令牌</code> 打开一次，
浏览器会记住它；之后正常访问即可。</p>
<p style="opacity:.6">令牌通过环境变量 <code>SPARKFLOW_UI_TOKEN</code> 设置。</p></div></html>"""

# 网关模式下页面被拒时给一页能看懂的话，而不是在桌面窗口里甩一段 JSON。
# 注意这里不发任何数据、不带任何接口信息，只是静态说明。
_GATEWAY_DENY_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>火花管家 · 没有访问权限</title>
<style>body{font:15px/1.7 -apple-system,"PingFang SC",sans-serif;background:#1b1410;
color:#f2e7dc;display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
div{max-width:520px;padding:28px 32px;border:1px solid rgba(255,255,255,.12);border-radius:14px}
b{color:#ffb27a}</style>
<div><h3 style="margin:0 0 12px">没有访问权限</h3>
<p>火花管家只允许<b>飞牛管理员</b>打开。当前登录的账号不是管理员，
或登录状态已经失效。</p>
<p style="opacity:.6">请用管理员账号登录飞牛，再从桌面上的「火花管家」图标进入。</p></div></html>"""


@app.middleware("http")
async def access_control(request: Request, call_next):
    """全站鉴权，覆盖静态文件与未来新增路由；网关模式同时处理路径前缀。"""
    path = request.url.path
    if _gateway_mode():
        prefix = os.getenv("SPARKFLOW_GATEWAY_PREFIX", "/app/sparkkeeper").rstrip("/")
        if path == prefix:
            return RedirectResponse(url=prefix + "/", status_code=308)
        if path.startswith(prefix + "/"):
            request.scope["path"] = path[len(prefix):] or "/"
            request.scope["raw_path"] = request.scope["path"].encode("utf-8")
        else:
            return JSONResponse(status_code=404, content={"detail": "未找到"})
    elif path == "/":
        # 只允许首页用一次性令牌换 cookie；其他路径必须已经通过鉴权。
        given = request.query_params.get("token", "").strip()
        token = _ui_token()
        if token and given and hmac.compare_digest(given, token):
            return await call_next(request)
    if not _authorized(request):
        if not _gateway_mode() and path == "/":
            return HTMLResponse(_LOGIN_PAGE, status_code=401)
        # 浏览器直接打开页面（桌面入口）时给说明页；接口调用仍回 JSON，前端好处理。
        wants_html = "text/html" in (request.headers.get("accept") or "")
        if _gateway_mode() and wants_html and request.method in ("GET", "HEAD"):
            return HTMLResponse(_GATEWAY_DENY_PAGE, status_code=403)
        return JSONResponse(status_code=401, content={"detail": "未授权"})
    if request.method not in SAFE_METHODS and not _same_origin(request):
        return JSONResponse(status_code=403, content={"detail": "拒绝跨站请求"})
    return await call_next(request)


@app.get("/")
def index(request: Request):
    # 控制台首页被访问 = 用户真的在用，按天记一次匿名活跃（幂等，失败不影响返回）
    from core import stats

    token = _ui_token()
    if token:
        given = request.query_params.get("token", "").strip()
        if given and hmac.compare_digest(given, token):
            # 用 ?token= 换一个 cookie 后跳回干净地址，后续请求（含二维码图片）
            # 都靠 cookie 自动带凭据，不需要把 token 留在地址栏或图片 URL 上。
            resp = RedirectResponse(url="/", status_code=303)
            resp.set_cookie(
                AUTH_COOKIE,
                _cookie_token(token),
                max_age=30 * 24 * 3600,
                httponly=True,
                samesite="lax",
                path="/",
            )
            stats.on_ui_open()
            return resp
        if not _authorized(request):
            return HTMLResponse(_LOGIN_PAGE, status_code=401)
    stats.on_ui_open()
    # 飞牛桌面应用用内嵌 WebView 打开控制台，会顽固缓存 index.html（强刷常常无效），
    # 导致升级后仍显示旧页面（例如新加的反馈按钮看不见）。这里显式要求每次重新验证，
    # 配合 FileResponse 自带的 ETag/Last-Modified，页面一更新就能被拉到。
    return FileResponse(
        os.path.join(STATIC, "index.html"),
        headers={"Cache-Control": "no-cache"},
    )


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


@app.get("/api/about")
def about(request: Request):
    """关于页：版本、使用说明、更新记录与署名（文案在 app/about.json）。"""
    _guard(request)
    data: dict = {}
    try:
        with open(os.path.join(APP_ROOT, "about.json"), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        log.warning("about.json 缺失或格式错误，返回最小信息")
    if not isinstance(data, dict):
        data = {}
    data["version"] = _read_version()
    data.setdefault("name", "火花管家")
    data.setdefault("code", "SPARKKEEPER")

    # 赞赏：只有赞赏码图片确实存在才下发 available，前端据此决定是否显示入口。
    # 缺图时不渲染按钮，也不出现空弹窗——宁可不提，也不留个点了没反应的按钮。
    sup = data.get("support")
    if not isinstance(sup, dict):
        sup = {}
    image = os.path.basename(str(sup.get("image") or "reward.png"))
    data["support"] = {
        "available": os.path.isfile(os.path.join(STATIC, image)),
        "image": "/static/" + image,
        "entry": sup.get("entry", ""),
        "lead": sup.get("lead", ""),
        "title": sup.get("title", "赞赏作者"),
        "text": sup.get("text", ""),
        "hint": sup.get("hint", ""),
    }
    return data


@app.get("/api/scheduler")
def scheduler_status(request: Request):
    """定时器心跳与当前调度配置，用于排查「页面正常但定时不触发」。"""
    _guard(request)
    from core.scheduler_status import read_heartbeat
    from utils.timeutil import get_tz, now_in

    config = load_config()
    hb = read_heartbeat()
    now = now_in(get_tz(config.get("timezone")))
    from utils.timeutil import window_config

    win = window_config(config["dispatch"])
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
        "windowStart": win[0] if win else "",
        "windowEnd": win[1] if win else "",
        "alive": alive,
        "heartbeatAgeSeconds": round(age, 1) if age is not None else None,
        "heartbeat": hb,
    }


LABEL_MAX = 32


def _clean_label(raw: object) -> str:
    """账号名净化：去掉控制符与零宽字符、压缩空白、限长。

    账号名会进下拉框、日志与通知正文；不设上限能塞进去几 MB，带零宽字符时
    页面上看起来是空的但实际非空，删除确认框里也认不出来是谁。
    """
    s = str(raw or "")
    # 换行/制表先变空格，避免 "a\nb" 被直接粘成 "ab"
    s = "".join(" " if ch in "\r\n\t" else ch for ch in s)
    s = "".join(ch for ch in s if ch.isprintable())
    s = re.sub(r"\s+", " ", s).strip()
    return s[:LABEL_MAX].rstrip()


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
    label = _clean_label((body or {}).get("label")) or "抖音主号"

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
    """删除账号：配置、专属好友、登录态（profile）与发送记录一起清掉。

    旧版只改配置不动 profile，界面上写"登录态会一并移除"但盘上 Cookie 还在，
    用户以为删干净了，实际上换个同 id 的账号就能复用登录态。
    """
    _guard(request)
    from core.config import save_config
    from core.douyin.session import account_lock, profile_path, remove_profile

    config = load_config()
    _account_or_404(config, account_id)

    had_profile = profile_path(account_id).exists()
    removed_profile = False
    try:
        # 扫码/抓取进行中时不能删：profile 正被 Chromium 占用，硬删会留半截目录。
        with account_lock(account_id, wait=0):
            removed_profile = remove_profile(account_id)

            config["accounts"] = [a for a in config["accounts"] if a.get("id") != account_id]

            removed_targets: list[str] = []
            other_refs = {
                t for a in config["accounts"] if isinstance(a, dict)
                for t in (a.get("targets") or [])
            }
            kept: list[dict] = []
            # 去重：旧配置里同一 target 可能有多份（同 id），顺手合并
            seen_ids: set[str] = set()
            for t in config["targets"]:
                if not isinstance(t, dict) or not t.get("id"):
                    continue
                tid = str(t["id"])
                if tid in seen_ids:
                    continue
                if tid not in other_refs:
                    removed_targets.append(tid)
                    continue
                seen_ids.add(tid)
                kept.append(t)
            config["targets"] = kept

            save_config(config)
    except RuntimeError:
        raise HTTPException(status_code=409, detail="该账号正在扫码或抓取，请等当前操作结束后再删")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("删除账号 %s 失败", account_id)
        raise HTTPException(status_code=500, detail=f"删除失败：{exc}") from exc

    purged = StateStore().purge_account(account_id)
    log.info("删除账号 id=%s，移除目标 %s，登录态%s，历史 %d 条",
             account_id, removed_targets, "已清" if removed_profile else "本就不存在", purged)
    return {
        "ok": True,
        "id": account_id,
        "removedTargets": removed_targets,
        "removedProfile": bool(removed_profile or had_profile),
    }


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
                "sticker": str(payload.get("sticker") or ""),
                "group": bool(payload.get("group")),
                "enabled": bool(t.get("enabled", True)),
            }
        )
    return out


def _pool_entry(m) -> dict | None:
    """把消息池条目归一成 {"type":"text","text":...} / {"type":"sticker","name":...}。

    池子里混着字符串（文字）与 dict（原生表情）；空条目返回 None 由调用方过滤。
    """
    if isinstance(m, str):
        t = m.strip()
        return {"type": "text", "text": t} if t else None
    if isinstance(m, dict):
        name = str(m.get("name") or "").strip()
        text = str(m.get("text") or "").strip()
        if str(m.get("type") or "").strip().lower() == "sticker" or (name and not text):
            return {"type": "sticker", "name": name} if name else None
        if text:
            return {"type": "text", "text": text}
    return None


@app.get("/api/settings/{account_id}")
def get_settings(request: Request, account_id: str):
    """读取账号的完整自动续火花设置；缺配置时给出明确提示。"""
    _guard(request)
    config = load_config()
    acc = _account_or_404(config, account_id)
    msgs = (config.get("workers", {}).get("douyin", {}).get("messages")) or []
    # 池子里可能混有 {"type":"sticker",...} 字典条目，默认内容取第一个字符串条目
    default_text = "在"
    if isinstance(msgs, (list, tuple)):
        for m in msgs:
            if isinstance(m, str) and m.strip():
                default_text = m
                break
    elif msgs:
        default_text = str(msgs)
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

    # 账号健康可见（2026-12-23 事故后新增）：把最近一次成功抓取的会话数挂到
    # 设置接口，前端账号区显示「上次抓取：N 个会话」——降级态（N 偏少或
    # 昵称变数字 ID）标黄并给出重新扫码的告警，不用等发送失败才发现。
    from core.douyin import client as _client

    streak_health = None
    with _streak_jobs_lock:
        done = [
            j for j in _streak_jobs.values()
            if j.get("accountId") == account_id
            and j.get("status") == "done"
            and j.get("finishedAt")
        ]
    if done:
        last = max(done, key=lambda j: float(j["finishedAt"]))
        convs = last.get("conversations") or []
        streak_health = {
            "count": len(convs),
            "finishedAt": last["finishedAt"],
            "degraded": _client.looks_degraded(c.get("name", "") for c in convs),
        }
        if streak_health["degraded"]:
            warnings.append(
                f"上次火花抓取结果异常（{streak_health['count']} 个会话），"
                "登录态疑似降级，请重新扫码登录"
            )

    from utils.timeutil import parse_daily_time, window_config
    dh, dm = parse_daily_time(config["dispatch"].get("dailyTime"))
    win = window_config(config["dispatch"])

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
            "windowStart": win[0] if win else "",
            "windowEnd": win[1] if win else "",
        },
        "defaultText": default_text,
        "pool": [e for e in (_pool_entry(m) for m in (msgs or [])) if e],
        "targets": targets,
        "warnings": warnings,
        "streakHealth": streak_health,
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
    kept = {
        str(t["id"]): t
        for t in config["targets"]
        if isinstance(t, dict) and t.get("id") and t.get("id") in other_ids
    }

    # 重建本账号目标。id 用好友名哈希，保证同名好友 id 稳定、历史连续。
    # 关键：两个账号选了同一个好友时，id 相同 —— 必须覆盖而不是追加，
    # 否则每次保存都会多一条，配置无限膨胀且同一好友被发两次（2026-12-05 实测）。
    merged = dict(kept)
    new_ids: list[str] = []
    seen: set[str] = set()
    for item in body.get("targets") or []:
        if not isinstance(item, dict):
            continue
        friend = _clean_label(item.get("friend"))[:64]
        if not friend or friend in seen:
            continue
        seen.add(friend)
        tid = "dy-" + hashlib.md5(friend.encode("utf-8")).hexdigest()[:10]
        text = str(item.get("text") or "").strip()[:200]
        sticker = str(item.get("sticker") or "").strip()[:60]
        payload = {"friend": friend, "text": text}
        if sticker:
            # 填了表情名就按原生表情发（优先于文字），清空输入框即恢复发文字
            payload["sticker"] = sticker
        if item.get("group"):
            # 群聊目标：每天发一条保活跃，群不计火花（worker 据此跳过火花回读）
            payload["group"] = True
        merged[tid] = {
            "id": tid,
            "label": friend,
            "enabled": True,
            "payload": payload,
        }
        new_ids.append(tid)
    config["targets"] = list(merged.values())

    acc = _account_or_404(config, account_id)
    acc["targets"] = new_ids
    # 请求里没带 enabled 时保持原值：旧实现默认 False，前端漏字段就把自动续火花静默关了
    acc["enabled"] = bool(body["enabled"]) if "enabled" in body else bool(acc.get("enabled", True))
    # 总闸常开，由账号级开关控制；避免关一个账号把全局调度也停了
    config["dispatch"]["enabled"] = True

    # 每天一个发送时间点；随机窗口 windowStart/windowEnd 成对且合法才生效
    from utils.timeutil import parse_daily_time, valid_daily_time
    dh, dm = parse_daily_time(body.get("dailyTime"))
    daily_time = f"{dh:02d}:{dm:02d}"
    config["dispatch"]["dailyTime"] = daily_time
    # maxAttemptsPerDay 不在这里写死：失败重试上限由 _migrate/ensure_config
    # 统一保底为 3（sent/needs_verification 仍按天去重），设置页写 1 会让
    # 配置文件与运行时语义打架（2026-12-04 现场排查）。
    config["dispatch"].pop("window", None)  # 清掉旧版窗口字段
    ws = str(body.get("windowStart") or "").strip()
    we = str(body.get("windowEnd") or "").strip()
    if valid_daily_time(ws) and valid_daily_time(we):
        config["dispatch"]["windowStart"] = ws
        config["dispatch"]["windowEnd"] = we
    else:
        config["dispatch"].pop("windowStart", None)
        config["dispatch"].pop("windowEnd", None)

    default_text = str(body.get("defaultText") or "").strip()[:200] or "在"
    dw = config.setdefault("workers", {}).setdefault("douyin", {})
    raw_pool = body.get("messages")
    if isinstance(raw_pool, list):
        # 设置页消息池编辑器整份提交：文字存字符串、表情存 dict（沿用旧格式）。
        # 池子被删空 → 回退默认文字，不留空池（空池运行时会发不出内容）。
        pool: list = []
        for item in raw_pool[:20]:
            e = _pool_entry(item)
            if not e:
                continue
            if e["type"] == "sticker":
                pool.append({"type": "sticker", "name": e["name"][:60]})
            elif e["text"][:200]:
                pool.append(e["text"][:200])
        dw["messages"] = pool or [default_text]
    else:
        # 旧客户端（不带 messages 字段）：默认文字放池首；手工往配置里加的
        # 字典条目（原生表情等）保留，别被界面保存冲掉
        old_pool = dw.get("messages")
        preserved = [m for m in (old_pool if isinstance(old_pool, list) else [])
                     if isinstance(m, dict)]
        dw["messages"] = [default_text] + preserved

    save_config(config)
    # 回显以实际落盘为准：坏窗口已被 pop，别把原始入参当生效值返回
    from utils.timeutil import window_config

    saved_win = window_config(config["dispatch"])
    win_note = (
        f"每天 {saved_win[0]}–{saved_win[1]} 内随机选一个时刻" if saved_win
        else f"每天 {daily_time}"
    )
    log.info("设置已保存 account=%s enabled=%s 目标=%d 发送时间=%s",
             account_id, acc["enabled"], len(new_ids), win_note)
    return {
        "ok": True,
        "accountId": account_id,
        "enabled": acc["enabled"],
        "targetCount": len(new_ids),
        "schedule": {
            "dailyTime": daily_time,
            "windowStart": saved_win[0] if saved_win else "",
            "windowEnd": saved_win[1] if saved_win else "",
        },
        "defaultText": default_text,
        "note": f"设置已保存，{win_note} 自动给每位好友发一条；当天已发过不会重复",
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
    from core import secrets

    config = load_config()
    n = config.get("notifications") or {}
    channels = n.get("channels") or {}
    bark = channels.get("bark") or {}
    webhook = channels.get("webhook") or {}
    # 凭据在 var/secrets.json（0600）里，配置里只有非敏感项；旧配置的残留值兜底读取
    bark_key = secrets.get("bark", "deviceKey") or str(bark.get("deviceKey") or "")
    webhook_url = secrets.get("webhook", "url") or str(webhook.get("url") or "")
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
    from core import secrets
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

    bark_in = body.get("bark") or {}
    bark["enabled"] = bool(bark_in.get("enabled", False))
    bark["baseUrl"] = str(bark_in.get("baseUrl") or "").strip()
    bark["group"] = str(bark_in.get("group") or "sparkkeeper").strip()[:40]
    bark["level"] = str(bark_in.get("level") or "active").strip()[:20]

    webhook_in = body.get("webhook") or {}
    webhook["enabled"] = bool(webhook_in.get("enabled", False))

    for ch, key, raw in (
        ("bark", "deviceKey", bark_in.get("deviceKey")),
        ("webhook", "url", webhook_in.get("url")),
    ):
        value = str(raw or "").strip()
        if not value or "•" in value:
            continue  # 空值或仍是掩码（用户没改）→ 保留原凭据
        if not value.startswith(("http://", "https://")) and key == "url":
            raise HTTPException(status_code=400, detail="Webhook 地址必须以 http:// 或 https:// 开头")
        secrets.put(ch, key, value)

    # 凭据不落 config.json：旧版本写在这里的字段顺手删掉
    for ch, key in (("bark", "deviceKey"), ("webhook", "url")):
        (channels.get(ch) or {}).pop(key, None)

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
    rows = StateStore().history(day=day, limit=max(1, min(limit, 200)))
    # 界面要显示账号名和好友名，不是内部 ID（douyin-aff1b259 这种对用户毫无意义，
    # 而且长 ID 会把表格列撑爆、被浏览器按连字符断成两行）。配置里查不到的
    # （账号已删除、好友已移除）回退成 ID，历史记录仍然可读。
    from core.config import accounts as _cfg_accounts
    from core.config import targets as _cfg_targets
    try:
        data = load_config()
        acc_labels = {a.id: a.label for a in _cfg_accounts(data)}
        tgt_labels = {tid: t.label for tid, t in _cfg_targets(data).items()}
    except Exception:  # noqa: BLE001 配置坏了不该让历史整块打不开
        acc_labels, tgt_labels = {}, {}
    for r in rows:
        aid = r.get("account_id") or ""
        tid = r.get("target_id") or ""
        r["account_label"] = acc_labels.get(aid) or aid
        r["target_label"] = tgt_labels.get(tid) or tid
    return rows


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
    ("webui", ("设置已保存", "火花抓取完成", "登录态疑似降级")),
    ("douyin.session", ("启动浏览器",)),
    ("douyin.client", ("私信浮层状态", "打开会话", "已发送给", "已回车发送", "登录态疑似降级")),
)


def _humanize_log(name: str, msg: str) -> str | None:
    """把技术日志翻成给用户看的一句话；不关心的返回 None。"""
    keep = next((prefixes for n, prefixes in _LOG_KEEP if n == name or name.endswith("." + n)), None)
    if keep is None or not any(msg.startswith(p) for p in keep):
        return None

    if msg.startswith("已到每天发送时间"):
        return "⏰ 到点，检查今天要不要发"
    if msg.startswith("调度完成"):
        # 把 [{...}] 里的关键数字抠出来，避免整坨 dict 糊到用户脸上。
        # skipped 后面的三个细分字段是新格式才有的（可选组）；旧日志行没有，
        # 匹配不到就走老文案，历史日志照样能翻译。
        try:
            items = re.findall(
                r"\{'account_id': '([^']*)'[^}]*?'skipped': (\d+), 'sent': (\d+), 'failed': (\d+), 'uncertain': (\d+)"
                r"(?:, 'skipped_done': (\d+))?(?:, 'skipped_cooling': (\d+))?(?:, 'skipped_exhausted': (\d+))?",
                msg,
            )
            parts = []
            for acc, skipped, sent, failed, uncertain, s_done, s_cool, s_exh in items:
                bits = []
                if int(sent):
                    bits.append(f"发出 {sent} 条")
                if int(failed):
                    bits.append(f"失败 {failed} 条")
                if int(uncertain):
                    bits.append(f"待确认 {uncertain} 条")
                if int(skipped):
                    # 注意：findall 对未参与匹配的可选组返回 ''（不是 None），
                    # 必须用真值判断，int('') 会抛异常被下面的兜底吞掉
                    if s_done:
                        # 新格式：按原因拆开说，别把"失败冷却中"说成"已处理过"
                        seg = []
                        if int(s_done):
                            seg.append(f"已完成 {s_done} 个")
                        if int(s_cool or 0):
                            seg.append(f"失败待重试 {s_cool} 个")
                        if int(s_exh or 0):
                            seg.append(f"重试次数已用尽 {s_exh} 个")
                        other = int(skipped) - int(s_done) - int(s_cool or 0) - int(s_exh or 0)
                        if other > 0:
                            seg.append(f"跳过 {other} 个")
                        bits.append("、".join(seg) if seg else f"跳过 {skipped} 个")
                    else:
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
    if msg.startswith("登录态疑似降级"):
        # 关键告警：原样透出 + 红色 emoji（前端按 ERROR 级别再上红字）
        return "🔴 " + msg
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
    """起一轮执行，立即返回 jobId；进度/结果用 /api/run/status/{jobId} 轮询。"""
    _guard(request)
    _prune_run_jobs()
    with _run_jobs_lock:
        for jid, job in _run_jobs.items():
            if job.get("status") == "running":
                # 已经在跑：复用，不再起第二个浏览器——否则同一天的目标会被并发发两次。
                return {"jobId": jid, "status": "running", "reused": True}
        job_id = uuid.uuid4().hex
        _run_jobs[job_id] = {
            "id": job_id,
            "status": "running",
            "force": force,
            "startedAt": time.time(),
            "detail": "正在执行…",
        }
        _run_cancel_events[job_id] = threading.Event()
    threading.Thread(target=_execute_run_job, args=(job_id, force), daemon=True).start()
    return {
        "jobId": job_id, "status": "running", "reused": False,
        "timeoutSeconds": int(RUN_JOB_TIMEOUT),
    }


@app.get("/api/run/status/{job_id}")
def run_status(request: Request, job_id: str):
    _guard(request)
    _prune_run_jobs()
    _expire_run_job_if_needed(job_id)
    snapshot = _run_job_snapshot(job_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return snapshot


@app.post("/api/run/cancel/{job_id}")
def cancel_run(request: Request, job_id: str):
    """放弃本轮执行：置位取消信号，worker 在下一个目标间隙收工。

    不做线程强杀——Playwright 正卡在页面动作里时强杀会留下半写状态库和僵尸浏览器；
    协作式取消保证已发送的记录完整，且前端能立刻拿到终态、按钮解锁。
    """
    _guard(request)
    with _run_jobs_lock:
        job = _run_jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在或已过期")
        if job.get("status") == "running":
            job["status"] = "cancelled"
            job["detail"] = "已停止本轮执行（已发送的不回滚）"
            job["finishedAt"] = time.time()
        ev = _run_cancel_events.get(job_id)
    if ev is not None:
        ev.set()
    return {"ok": True, "jobId": job_id, "status": job.get("status")}


# ---------------------------------------------------------------- 抖音登录

@app.post("/api/douyin/login/{account_id}")
def douyin_login(request: Request, account_id: str, force: bool = False, relogin: bool = False):
    """后台起浏览器等扫码，立即返回 token，前端轮询状态。

    force=true 会把还没结束的上一轮（含卡在二次验证里的）取消掉重来。
    relogin=true 强制重新登录：profile 已有登录 cookie 也清掉重扫——
    登录态被服务端降级（cookie 在但会话列表不正常，2026-12-23 事故）时
    的恢复入口；不加它，已有 cookie 会短路「已有登录态，无需扫码」出不了码。
    """
    _guard(request)
    from core.douyin.login import start_login

    sess = start_login(account_id, force=force, relogin=relogin)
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
    _prune_streak_jobs()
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
            return {
                "jobId": running,
                "status": "running",
                "startedAt": _streak_jobs[running].get("startedAt"),
            }
        job_id = uuid.uuid4().hex[:12]
        _streak_jobs[job_id] = {
            "accountId": account_id,
            "status": "pending",
            "stage": "browser",
            "detail": "正在启动浏览器…",
            "startedAt": time.time(),
        }
    threading.Thread(
        target=_run_streak_job, args=(job_id, account_id), daemon=True
    ).start()
    return {
        "jobId": job_id,
        "status": "pending",
        "startedAt": _streak_jobs[job_id].get("startedAt"),
    }


@app.get("/api/douyin/streaks/job/{job_id}")
def douyin_streaks_job(request: Request, job_id: str):
    """轮询火花抓取任务状态：running → done / error。"""
    _guard(request)
    with _streak_jobs_lock:
        job = _streak_jobs.get(job_id)
        if not job:
            return JSONResponse(status_code=404, content={"error": "job_not_found"})
        return dict(job)


@app.get("/api/douyin/streaks/last")
def douyin_streaks_last(request: Request):
    """最近一次成功的火花抓取结果。

    结果只在 Web 进程内存里，页面刷新（F5）后靠这个接口恢复总览与列表，
    否则刚读到的火花数一刷新就变回「点刷新读取」。容器重启后自然失效。
    注意：本路由必须注册在 /api/douyin/streaks/{account_id} 之前，否则会被它吃掉。
    """
    _guard(request)
    with _streak_jobs_lock:
        done = [
            job for job in _streak_jobs.values()
            if job.get("status") == "done" and isinstance(job.get("conversations"), list)
        ]
        if not done:
            return {"found": False}
        job = max(done, key=lambda j: j.get("finishedAt") or 0)
        return {
            "found": True,
            "accountId": job.get("accountId"),
            "finishedAt": job.get("finishedAt"),
            "conversations": job.get("conversations"),
        }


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
        # 兼容用的同步旧接口：异常原文只写日志，不回前端（可能含路径/URL/令牌片段）。
        log.exception("读取火花状态失败")
        detail = str(exc).strip() if isinstance(exc, RuntimeError) else ""
        return JSONResponse(
            status_code=500,
            content={"error": _error_label(exc), "detail": detail or "读取失败，详情见运行日志"},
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
    text = str(body.get("text") or "").strip()
    sticker = str(body.get("sticker") or "").strip()
    if not text and not sticker:
        text = "1"
    if not account_id or not friend:
        raise HTTPException(status_code=400, detail="需要 accountId 与 friend")

    import asyncio

    def _do_send() -> dict:
        # 同步 Playwright 不能跑在 asyncio 事件循环里，否则报
        # "Sync API inside the asyncio loop"。丢到工作线程执行即可。
        from core.models import Account, Target
        from core.workers.douyin_worker import DouyinWorker

        payload = {"friend": friend, "text": text}
        if sticker:
            payload["sticker"] = sticker
        worker = DouyinWorker(options={})
        result = worker.send(
            Account(id=account_id, label=account_id, worker="douyin"),
            Target(id="manual", label=friend, payload=payload),
        )
        return {"ok": result.ok, "evidence": result.evidence, "detail": result.detail}

    return await asyncio.to_thread(_do_send)


def run_web_app(host: str = "0.0.0.0", port: int = 8787) -> None:
    import uvicorn

    if _gateway_mode():
        socket_path = os.getenv("SPARKFLOW_GATEWAY_SOCKET", "").strip()
        if not socket_path:
            raise RuntimeError("网关模式必须设置 SPARKFLOW_GATEWAY_SOCKET")
        os.makedirs(os.path.dirname(socket_path), exist_ok=True)
        if os.path.exists(socket_path):
            os.unlink(socket_path)
        uvicorn.run(app, uds=socket_path, log_level="info")
    else:
        # 没有令牌就没有身份来源：只监听回环，绝不对局域网/公网开 0.0.0.0。
        # 独立部署的用户会看到 8787 连不上，日志里有明确原因，好过"能连但全 401"。
        if not _ui_token() and host not in ("127.0.0.1", "localhost", "::1"):
            log.warning(
                "未配置 SPARKFLOW_UI_TOKEN：没有身份来源，已强制只监听 127.0.0.1（忽略 host=%s）。"
                "需要远程访问请先设置访问令牌。", host,
            )
            host = "127.0.0.1"
        uvicorn.run(app, host=host, port=port, log_level="info")
