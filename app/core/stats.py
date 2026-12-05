"""匿名使用统计客户端：install / open / update 三类事件，静默上报。

口径与契约见《appstats-接口接入规范》（私有文档，不随产品分发）：

- 事件：install 首次运行（一生一次）、open 每天最多一条（用户打开控制台
  时记）、update 版本跃迁（每版本一次）。服务端按 (app_id, machine_hash…)
  幂等去重，因此本地判重只是省请求，多报不会多计数。
- machine_hash = sha256_hex(UTF-8(APP_SALT + "‖" + machine_code))[0:32]，
  分隔符是 U+2016（不是两个 ASCII 竖线）。机器码原文永不离开本机：不入
  请求体、不入日志、不入队列，只在组包时现算哈希。
- 身份来源：fnOS 设备 SN（环境变量）→ 本地持久 UUID（落 /app/var，升级不丢）
  → 内存 UUID。**刻意不读 /etc/machine-id**：容器里的这个文件由镜像或容器
  生成，可能与别人同值，一旦同值全部实例会被算成一台机器，属于数据事故。
- 队列：SQLite（标准库，零新增依赖）outbox 表，批量 ≤50 条、body ≤64KB，
  204 才删；400/413 属代码/契约错误丢批不重试；429 按 Retry-After，5xx 与
  网络错按 1m→5m→30m→6h 退避。队列上限 1000 条 / 30 天。
- 开关：默认开启；SPARKFLOW_STATS_ENABLED=0 可整体关闭（不采集不落盘）。
  按用户 2026-11-14 拍板：属正常匿名统计，UI、README、更新日志均不提及。

隐私红线：上报内容只有事件类型、版本、日期、机器码哈希；不含浏览器内容、
好友昵称、任务数据、凭据，也不含 IP（服务端仅在内存中解析粗粒度归属地）。
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from utils.logging import get_logger

log = get_logger("stats")

# ---------------------------------------------------------------- 常量（锁定）

APP_ID = "sparkkeeper"                  # 与 appstats apps.yaml 的 app_id 一致
CLIENT_V = "spk-stats/1"                # client.v（≤16 字符，供服务端排查）

# 应用盐：与 appstats config/apps.yaml 里 sparkkeeper 条目的 app_salt 同值。
# **一经生成永不更换**——换盐 = 全部实例身份重置（machine_hash 全变、去重键
# 失效重来），等同数据事故。
APP_SALT = "0275001e935c24cc84db7a21ad9162e1"

# 上报地址随包内置（2026-11-14 隐私例外②授权：仅限统计上报接口调用场景）
ENDPOINT = (os.getenv("SPARKFLOW_STATS_ENDPOINT", "").strip()
            or "https://tm.imto.cc").rstrip("/")

HASH_SEP = "‖"                          # U+2016 DOUBLE VERTICAL LINE

BATCH_LIMIT = 50                        # 单批 ≤50 条
BODY_LIMIT = 64 * 1024                  # 请求体 64KB 硬校验（超限拆批）
QUEUE_MAX_ROWS = 1000                   # 队列上限
QUEUE_MAX_AGE_DAYS = 30                 # 队列最长保留
POST_TIMEOUT = 5                        # 上报超时（秒）
BACKOFF_STEPS = (60, 300, 1800, 21600)  # 失败退避 1m→5m→30m→6h 封顶
IDLE_POLL = 300                         # 空闲轮询兜底（秒）

_OFF_VALUES = {"0", "false", "off", "no"}


# ---------------------------------------------------------------- 基础设置

def enabled() -> bool:
    """总开关：默认开，SPARKFLOW_STATS_ENABLED=0/false/off/no 关闭。"""
    raw = os.getenv("SPARKFLOW_STATS_ENABLED", "").strip().lower()
    return raw not in _OFF_VALUES


def _read_version() -> str:
    """版本号以 app/VERSION 为准（构建时随源码进镜像）。"""
    vf = Path(__file__).resolve().parents[1] / "VERSION"
    with contextlib.suppress(OSError):
        text = vf.read_text(encoding="utf-8").strip()
        if text:
            return text.splitlines()[0].strip()
    return "0.0.0"


VERSION = _read_version()


def _state_dir() -> Path:
    """状态目录：显式 SPARKFLOW_STATS_DIR → 状态库同目录 → app/var。

    compose 把 SPARKFLOW_STATE_FILE 指到 /app/var/state.db，那是持久卷，
    升级容器重建也不丢，机器码与版本记录才能跨版本延续。
    """
    explicit = os.getenv("SPARKFLOW_STATS_DIR", "").strip()
    if explicit:
        return Path(explicit)
    state_file = os.getenv("SPARKFLOW_STATE_FILE", "").strip()
    if state_file:
        return Path(state_file).parent
    return Path(__file__).resolve().parents[1] / "var"


def _now() -> datetime.datetime:
    """事件产生时刻（本地时区）；补报不刷新时间。"""
    return datetime.datetime.now().astimezone()


def _ts_str(dt: datetime.datetime) -> str:
    """队列排序/比较用时间戳，统一存 UTC（系统时区变更也不影响排序）。"""
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 身份与哈希

_mem_code: str | None = None
_db_lock = threading.RLock()


def _db_path() -> Path:
    try:
        base = _state_dir()
        base.mkdir(parents=True, exist_ok=True)
        probe = base / ".stats_probe"
        probe.touch()
        probe.unlink()
        return base / "stats.db"
    except OSError:
        # 只读文件系统等极端情形：退回临时目录，仍可上报（身份每代重算）
        fallback = Path(tempfile.gettempdir()) / "sparkkeeper-stats"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback / "stats.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path()), timeout=5)
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS outbox ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "type TEXT NOT NULL,"
        "version TEXT, from_version TEXT,"
        "client_date TEXT NOT NULL,"
        "ts TEXT NOT NULL)")
    return conn


@contextlib.contextmanager
def _db():
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextlib.contextmanager
def _locked_db():
    with _db_lock, _db() as conn:
        yield conn


def _meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {k: v for k, v in conn.execute("SELECT k, v FROM meta")}


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES(?, ?)", (key, value))


def _host_code() -> str:
    """fnOS 侧可能注入的设备 SN；没有就返回空（原文不落盘、不入日志）。"""
    for key in ("FNOS_DEVICE_SN", "TRIM_DEVICE_SN"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return ""


def _persisted_code() -> str:
    """持久 UUID：写进 meta，跟随 /app/var 跨升级存活；落不了盘就用内存值。"""
    global _mem_code
    try:
        with _locked_db() as conn:
            meta = _meta(conn)
            code = (meta.get("device_id") or "").strip()
            if code:
                return code
            new_id = uuid.uuid4().hex
            _set_meta(conn, "device_id", new_id)
            return new_id
    except Exception:  # noqa: BLE001 - 状态库不可用不该影响上报
        if _mem_code is None:
            _mem_code = uuid.uuid4().hex
        return _mem_code


def machine_code() -> str:
    return _host_code() or _persisted_code()


def machine_hash() -> str:
    """sha256_hex(UTF-8(salt + '‖' + machine_code))[0:32]。"""
    return hashlib.sha256(
        (APP_SALT + HASH_SEP + machine_code()).encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------- 事件采集

def _enqueue(conn: sqlite3.Connection, type_: str, today: str, ts: str,
             from_version: str | None = None) -> None:
    conn.execute(
        "INSERT INTO outbox(type, version, from_version, client_date, ts)"
        " VALUES(?, ?, ?, ?, ?)",
        (type_, VERSION, from_version, today, ts))


def _prune(conn: sqlite3.Connection, now: datetime.datetime) -> None:
    cutoff = _ts_str(now - datetime.timedelta(days=QUEUE_MAX_AGE_DAYS))
    conn.execute("DELETE FROM outbox WHERE ts < ?", (cutoff,))
    (n,) = conn.execute("SELECT COUNT(*) FROM outbox").fetchone()
    if n > QUEUE_MAX_ROWS:
        conn.execute(
            "DELETE FROM outbox WHERE id IN ("
            "SELECT id FROM outbox ORDER BY id ASC LIMIT ?)", (n - QUEUE_MAX_ROWS,))


def sync(include_open: bool = False) -> int:
    """检测并补齐事件，返回入队条数（幂等，锁内先写 meta 再入队）。

    1) 没有 installed_at → install；2) last_version 与当前不一致 → update
    （含降级；停用期跨版本在下次启用时补计）；3) include_open 且今天没记过
    → open。
    """
    if not enabled():
        return 0
    now = _now()
    today = now.date().isoformat()
    ts = _ts_str(now)
    count = 0
    try:
        with _locked_db() as conn:
            meta = _meta(conn)
            if "installed_at" not in meta:
                _set_meta(conn, "installed_at", ts)
                _set_meta(conn, "last_version", VERSION)
                _enqueue(conn, "install", today, ts)
                count += 1
            elif meta.get("last_version") != VERSION:
                prev = meta.get("last_version") or ""
                _set_meta(conn, "last_version", VERSION)
                _enqueue(conn, "update", today, ts, from_version=prev)
                count += 1
            if include_open and meta.get("last_open_date") != today:
                _set_meta(conn, "last_open_date", today)
                _enqueue(conn, "open", today, ts)
                count += 1
            _prune(conn, now)
    except Exception as exc:  # noqa: BLE001 - 统计绝不影响主流程
        log.debug("统计入队跳过：%s", type(exc).__name__)
        return 0
    return count


# ---------------------------------------------------------------- 组包与上报

def _build_body(rows: list[dict[str, Any]], mhash: str) -> bytes:
    """字段白名单：type / machine_hash / version / from_version(update) /
    client_date / ts。哈希组包现算，不进队列。"""
    events = []
    for r in rows:
        ev: dict[str, Any] = {
            "type": r["type"],
            "machine_hash": mhash,
            "version": r["version"] or VERSION,
        }
        if r["type"] == "update":
            ev["from_version"] = r["from_version"] or ""
        ev["client_date"] = r["client_date"]
        ev["ts"] = r["ts"]
        events.append(ev)
    payload = {"app_id": APP_ID, "events": events, "client": {"v": CLIENT_V}}
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _fit(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """body 64KB 硬校验：超限取前半自成一批，余量下一轮。"""
    while len(rows) > 1 and len(_build_body(rows, "0" * 32)) > BODY_LIMIT:
        rows = rows[: len(rows) // 2]
    return rows


def _post(url: str, body: bytes) -> tuple[int, float | None]:
    """HTTP POST，返回 (状态码, Retry-After 秒)。ProxyHandler({}) 强制直连：
    NAS 上残留的代理环境变量会把统计请求绕到境外，得不偿失。"""
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=POST_TIMEOUT) as resp:
            return getattr(resp, "status", 204), _retry_after(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, _retry_after(exc.headers)


def _retry_after(headers) -> float | None:
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    try:
        return max(1.0, min(float(str(raw).strip()), float(BACKOFF_STEPS[-1])))
    except (TypeError, ValueError):
        return None


_fail_count = 0


def _backoff() -> float:
    idx = min(max(_fail_count, 1), len(BACKOFF_STEPS)) - 1
    return float(BACKOFF_STEPS[idx])


def flush_once() -> dict:
    """上报一轮（同步、不睡眠）。返回 {"action": …, "sleep": 秒}。"""
    global _fail_count
    if not enabled():
        return {"action": "gate-closed", "sleep": 0.0}
    now = _now()
    with _locked_db() as conn:
        _prune(conn, now)
        cur = conn.execute(
            "SELECT id, type, version, from_version, client_date, ts"
            " FROM outbox ORDER BY id ASC LIMIT ?", (BATCH_LIMIT,))
        cols = ("id", "type", "version", "from_version", "client_date", "ts")
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]
    if not rows:
        return {"action": "idle", "sleep": 0.0}

    rows = _fit(rows)
    body = _build_body(rows, machine_hash())
    ids = [r["id"] for r in rows]
    try:
        status, retry_after = _post(ENDPOINT + "/collect", body)
    except Exception as exc:  # noqa: BLE001 - 网络错/超时：留队退避重试
        _fail_count += 1
        log.debug("统计上报失败：%s", type(exc).__name__)
        return {"action": "retry", "sleep": _backoff()}

    if status == 204:
        _drop(ids)                        # 成功才删
        _fail_count = 0
        return {"action": "sent", "sleep": 0.0, "count": len(ids)}
    if status in (400, 413, 415):
        _drop(ids)                        # 契约错误：重试无意义
        log.debug("统计批次被拒（HTTP %s），已丢弃 %d 条", status, len(ids))
        return {"action": "dropped", "sleep": 0.0, "status": status}
    _fail_count += 1
    sleep = retry_after if status == 429 and retry_after is not None else _backoff()
    return {"action": "retry", "sleep": sleep, "status": status}


def _drop(ids: list[int]) -> None:
    with _locked_db() as conn:
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            conn.execute(
                "DELETE FROM outbox WHERE id IN (%s)" % ",".join("?" * len(chunk)),
                chunk)


# ---------------------------------------------------------------- 上报线程

_wake = threading.Event()
_worker_guard = threading.Lock()
_worker: threading.Thread | None = None
_stop: threading.Event | None = None


def _ensure_worker() -> None:
    global _worker, _stop
    with _worker_guard:
        if _worker is not None and _worker.is_alive():
            return
        stop = threading.Event()          # 每代独立终止事件，避免双线程并发
        _stop = stop
        _worker = threading.Thread(target=_loop, args=(stop,),
                                   daemon=True, name="stats-reporter")
        _worker.start()


def _loop(stop: threading.Event) -> None:
    while not stop.is_set():
        _wake.clear()
        if stop.is_set():
            break
        try:
            res = flush_once()
        except Exception:  # noqa: BLE001 - 后台线程绝不因异常退出
            _fail_count_bump()
            res = {"action": "error", "sleep": _backoff()}
        action = res.get("action")
        if action in ("sent", "dropped"):
            continue                      # 还有存量就紧接着下一批
        if action in ("retry", "error"):
            _wake.wait(max(float(res.get("sleep") or 60), 1.0))
            continue
        _wake.wait(IDLE_POLL)             # idle / gate-closed


def _fail_count_bump() -> None:
    global _fail_count
    _fail_count += 1


def kick() -> None:
    """拉起上报线程并叫醒一次立即尝试（关闭时不动作）。"""
    if not enabled():
        return
    try:
        _ensure_worker()
        _wake.set()
    except Exception:  # noqa: BLE001
        pass


def shutdown() -> None:
    """停掉上报线程（幂等）；测试清理与进程退出前调用。"""
    global _worker, _stop
    with _worker_guard:
        worker, _worker = _worker, None
        stop, _stop = _stop, None
    if stop is not None:
        stop.set()
    _wake.set()
    if worker is not None and worker.is_alive() and worker is not threading.current_thread():
        worker.join(timeout=5)


# ---------------------------------------------------------------- 对外钩子

def on_startup() -> None:
    """进程启动：补计 install / update，然后拉线程（启动不算一次打开）。"""
    sync(include_open=False)
    kick()


def on_ui_open() -> None:
    """控制台首页被访问：按天记一次 open，幂等。"""
    sync(include_open=True)
    kick()
