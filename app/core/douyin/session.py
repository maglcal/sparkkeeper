"""持久化浏览器会话：每个抖音账号一个独立的 profile 目录。

登录态保存在 profile 里（Cookie + localStorage），所以只要扫码一次，之后
cron 每次起进程都能直接复用，不需要重复登录。

引擎选择（SPARKFLOW_ENGINE，分支 obscura-engine 实验）：
- chromium（默认）：Playwright 起 Chromium，容器里配 Xvfb 有头运行。
- obscura：外接 Obscura headless 引擎（Rust + V8），通过 CDP 用
  Playwright connect_over_cdp 驱动。纯无头引擎，没有"有头"模式；
  抖音安全 SDK 是否放行取决于引擎的 stealth 反检测能力（实验验证点）。
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

try:  # POSIX（Linux 容器 / 飞牛）用真正的跨进程文件锁
    import fcntl
except ImportError:  # Windows 本机开发无 fcntl，退化为进程内锁
    fcntl = None

from core.douyin.display import ensure_display
from utils.logging import get_logger

log = get_logger("douyin.session")

# 默认落在 /app/var 下：compose 只把 /app/var 挂成持久卷，
# 放 /app/data 的话容器一重建登录态就没了。
DEFAULT_PROFILE_ROOT = os.getenv("SPARKFLOW_PROFILE_ROOT", "/app/var/douyin")


def _harden_dir(path: Path) -> None:
    """登录态目录收紧到 0700：里面是 Cookie/存储凭据，同机其他账号不该能读。

    容器里虽然有独立用户，但用户可能把 var 目录映射到共享卷；Windows 上 chmod
    基本是空操作，失败也不该影响主流程，所以只做尽力而为。
    """
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
# 私信浮层是固定宽度布局（会话列表 + 对话区，合计约 760px），
# 1440x900 纯属浪费：视口越大，Chromium 合成的图层位图越大。
# 实测再降到 1152x720 只省约 13MB，却可能让验证弹窗需要滚动，
# 不值得——保持 1280x800，把省内存的功夫放在进程合并上。
VIEWPORT = {"width": 1280, "height": 800}

# 抓取火花 / 发消息只读文字，不需要图片。图片拦截在 client.block_resources
# 里做（必须与视频拦截在同一个 page 级 handler，否则会被 Playwright
# 的"页面路由优先"规则吃掉）。这里的默认值由调用方读取。
BLOCK_IMAGES_ENV = "SPARKFLOW_BLOCK_IMAGES"

# 只有这几个 cookie 才算真的登录了。
# passport_csrf_token 之类在未登录时同样存在，拿它当标志会误判成"已登录"。
SESSION_COOKIE_NAMES = ("sessionid", "sessionid_ss", "sid_tt")

# 同一个 profile 目录不允许两个 Chromium 同时打开（Playwright 会直接崩）。
# 调度器、控制台扫码、状态查询可能并发，这里按账号串行化。
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
LOCK_WAIT_SECONDS = 180

# 全局浏览器并发上限。4G 主机上两个 Chromium 同时跑基本必 OOM，
# 所以默认只允许 1 个：多账号/多任务会排队，宁慢不崩。
# 内存宽裕的机器可用 SPARKFLOW_BROWSER_CONCURRENCY 调大。
BROWSER_CONCURRENCY = max(1, int(os.getenv("SPARKFLOW_BROWSER_CONCURRENCY", "1") or "1"))
BROWSER_SLOT_WAIT_SECONDS = float(os.getenv("SPARKFLOW_BROWSER_WAIT_SECONDS", "600"))
_BROWSER_SLOTS = threading.BoundedSemaphore(BROWSER_CONCURRENCY)

# ---- Obscura 引擎（SPARKFLOW_ENGINE=obscura 时启用）----
ENGINE = (os.getenv("SPARKFLOW_ENGINE", "chromium") or "chromium").strip().lower()
OBSCURA_BIN = os.getenv("SPARKFLOW_OBSCURA_BIN", "obscura")
OBSCURA_PORT = int(os.getenv("SPARKFLOW_OBSCURA_PORT", "9222"))
OBSCURA_HOST = os.getenv("SPARKFLOW_OBSCURA_HOST", "127.0.0.1")
# Obscura 不读系统字体，渲染构建必须显式喂字体目录，否则页面全是豆腐块
# （既是显示问题，也是「环境缺字体」这个显眼的异常信号）。
# Windows: C:\\Windows\\Fonts；Linux 容器：把字体目录挂进来后指给本变量。
OBSCURA_FONT_DIR = os.getenv("SPARKFLOW_OBSCURA_FONT_DIR", "")
# stealth 反检测构建才带 --stealth（官方 release 是分构建发布的）
OBSCURA_STEALTH = os.getenv("SPARKFLOW_OBSCURA_STEALTH", "1") != "0"
OBSCURA_SPAWN_WAIT_SECONDS = float(os.getenv("SPARKFLOW_OBSCURA_SPAWN_WAIT", "20"))


def _cdp_port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def _ensure_obscura_serve(storage_dir: Path) -> subprocess.Popen | None:
    """确保有一个 obscura serve 在跑，返回本次拉起的进程（复用时为 None）。

    storage-dir 交给 Obscura 自己管持久化（cookie/storage），与 Chromium
    profile 目录不是一回事——目录复用没问题，只是布局不同。
    """
    if _cdp_port_open(OBSCURA_HOST, OBSCURA_PORT):
        return None  # 已有实例（比如 serve_all.sh 托管的），直接复用
    cmd = [
        OBSCURA_BIN, "serve",
        "--port", str(OBSCURA_PORT),
        "--storage-dir", str(storage_dir),
    ]
    if OBSCURA_STEALTH:
        cmd.append("--stealth")
    if OBSCURA_FONT_DIR:
        cmd.extend(["--font-dir", OBSCURA_FONT_DIR])
    log.info("拉起 Obscura：%s", " ".join(cmd))
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    deadline = time.monotonic() + OBSCURA_SPAWN_WAIT_SECONDS
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Obscura serve 提前退出（code={proc.returncode}），检查 {OBSCURA_BIN} 是否可用")
        if _cdp_port_open(OBSCURA_HOST, OBSCURA_PORT):
            return proc
        time.sleep(0.3)
    proc.terminate()
    raise RuntimeError(f"Obscura serve {OBSCURA_SPAWN_WAIT_SECONDS:.0f} 秒内未监听 CDP 端口 {OBSCURA_PORT}")


@contextmanager
def _open_obscura_browser(
    account_id: str,
    *,
    timeout_ms: int,
    wait: float | None,
):
    """Obscura 后端：connect_over_cdp 产出与 Chromium 路径等价的 ctx。

    已知差异（均为 Obscura CDP 子集限制，实验观察项）：
    - 视口/locale/时区等 context 选项依赖 Emulation 域，Obscura 未实现，会被忽略；
    - 登录态存 Obscura 自己的 storage-dir，has_session_cookie_on_disk 的
      Chromium Cookies SQLite 旁路读不到，会回退起浏览器确认（多一次开销）。
    """
    from playwright.sync_api import sync_playwright

    path = profile_dir(account_id)
    log.info("启动 Obscura 会话 profile=%s port=%d stealth=%s",
             path, OBSCURA_PORT, OBSCURA_STEALTH)

    if wait == 0:
        if not _BROWSER_SLOTS.acquire(blocking=False):
            raise RuntimeError("浏览器并发已满，只读检查跳过（wait=0）")
    else:
        if not _BROWSER_SLOTS.acquire(timeout=BROWSER_SLOT_WAIT_SECONDS):
            raise RuntimeError(
                f"等待浏览器空闲超过 {BROWSER_SLOT_WAIT_SECONDS:.0f} 秒"
                f"（并发上限 {BROWSER_CONCURRENCY}）"
            )

    proc = None
    try:
        with account_lock(account_id, wait=wait), sync_playwright() as p:
            proc = _ensure_obscura_serve(path)
            endpoint = f"http://{OBSCURA_HOST}:{OBSCURA_PORT}"
            browser = p.chromium.connect_over_cdp(endpoint)
            # connect_over_cdp 附带默认 context；new_context 的选项会被忽略，
            # 统一用默认 context，行为与 Chromium 路径的 persistent context 最接近。
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            ctx.set_default_timeout(timeout_ms)
            try:
                yield ctx
            finally:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    log.warning("Obscura 会话关闭异常", exc_info=True)
                try:
                    # 只断 CDP 连接，不杀引擎进程（browser 不是我们 launch 的）
                    browser.close()
                except Exception:  # noqa: BLE001
                    pass
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        _BROWSER_SLOTS.release()


def _profile_lock_target(account_id: str) -> Path:
    """跨进程锁的目标：profile 目录本身。

    以前锁的是目录里的 .browser.lock 文件。飞牛的持久化目录由平台以 root 建，
    容器内普通用户没有写权限时，创建这个文件直接 EACCES，整个账号读不出来。
    改成对目录 fd 加 flock：flock 不需要写权限，也不会留下残留文件。
    """
    p = profile_path(account_id)
    try:
        p.mkdir(parents=True, exist_ok=True)
        _harden_dir(p)
    except PermissionError as exc:
        # 典型场景：飞牛把数据目录建成了 root 属主，容器内普通用户写不进去。
        # 原样抛 PermissionError 前端只会显示"读取失败"，用户完全看不出该怎么办。
        raise RuntimeError(
            f"账号数据目录不可写：{p}（权限不足）。请重启应用让容器重新对齐目录属主；"
            "仍失败说明宿主目录被改成了其他属主，需在 NAS 上把该目录的属主改回应用用户。"
        ) from exc
    if not os.access(p, os.W_OK):
        raise RuntimeError(
            f"账号数据目录不可写：{p}（目录存在但当前用户没有写权限）。"
            "请重启应用让容器重新对齐目录属主。"
        )
    return p


@contextmanager
def account_lock(account_id: str, *, wait: float | None = None):
    """按账号串行化浏览器使用（跨进程）。

    cron_runner 与 Web 是**两个进程**，进程内 threading.Lock 拦不住彼此，
    曾导致同一个 profile 被两个 Chromium 同时打开（Opening in existing
    browser session）。这里在 POSIX 上用 flock 加跨进程文件锁，两进程抢同一把锁。

    wait=None 用默认等待；wait=0 表示立刻尝试、拿不到就抛（供只读检查用，
    避免"扫码进行中"把状态接口一起拖住）。
    """
    with _LOCKS_GUARD:
        local_lock = _LOCKS.setdefault(account_id, threading.Lock())
    timeout = LOCK_WAIT_SECONDS if wait is None else wait

    if fcntl is None:
        # Windows 本机开发：无 fcntl，退化为进程内锁（行为与旧版一致）
        if not local_lock.acquire(timeout=timeout):
            raise RuntimeError(f"账号 {account_id} 的浏览器忙了 {timeout:.0f} 秒还没释放")
        try:
            yield
        finally:
            local_lock.release()
        return

    # 先过进程内锁，再过跨进程文件锁：双保险，同进程内也不浪费 flock 轮询。
    if not local_lock.acquire(timeout=timeout):
        raise RuntimeError(f"账号 {account_id} 的浏览器忙了 {timeout:.0f} 秒还没释放")
    try:
        lock_target = _profile_lock_target(account_id)
        try:
            # 目录用只读 fd 打开即可：flock 作用于 inode，不要求写权限。
            fd = os.open(str(lock_target), os.O_RDONLY)
        except PermissionError as exc:
            raise RuntimeError(
                f"无法锁定账号数据目录：{lock_target}（权限不足）。"
                "请重启应用让容器重新对齐目录属主。"
            ) from exc
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(
                            f"账号 {account_id} 的浏览器被另一进程占用超过 {timeout:.0f} 秒"
                        )
                    time.sleep(0.3)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except Exception:  # noqa: BLE001
                    log.warning("释放 profile 文件锁异常", exc_info=True)
        finally:
            os.close(fd)
    finally:
        local_lock.release()


def _profile_name(account_id: str) -> str:
    """账号 id → profile 目录名。所有入口必须共用这一处净化规则。"""
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in account_id)


def profile_path(account_id: str) -> Path:
    """profile 目录路径（不创建）。用于读取/删除，避免仅查询就建出空目录。"""
    return Path(DEFAULT_PROFILE_ROOT) / _profile_name(account_id)


def profile_dir(account_id: str) -> Path:
    p = profile_path(account_id)
    p.mkdir(parents=True, exist_ok=True)
    _harden_dir(p)
    return p


def profile_ready(account_id: str) -> bool:
    """profile 里是否已经有内容（大致等价于"扫过码"）。"""
    p = profile_path(account_id)
    if not p.exists():
        return False
    return any(p.iterdir())


def remove_profile(account_id: str) -> bool:
    """删除账号时连带清掉它的浏览器 profile（登录态）。

    参数化路径必须是净化后的目录，且解析后仍在 PROFILE_ROOT 之内才动手：
    account_id 来自配置文件（用户可编辑），不能拿它直接拼路径去 rmtree。
    返回是否真的删掉了目录。
    """
    root = Path(DEFAULT_PROFILE_ROOT).resolve()
    target = profile_path(account_id)
    if not target.exists():
        return False
    real = target.resolve()
    if real == root or root not in real.parents:
        raise ValueError(f"拒绝对 profile 根目录之外动手：{real}")
    shutil.rmtree(real, ignore_errors=False)
    return True


# Chromium 上次非正常退出（容器重启 / 被 kill）会在 profile 里留下 Singleton 锁，
# 下次启动直接报 "Chromium is already running / profile appears to be in use"，
# 浏览器起不来、二维码空白。程序内 account_lock 已保证本进程串行，容器又是单实例，
# 所以在启动失败兜底时清掉这些锁文件是安全的。
_PROFILE_LOCK_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")
_PROFILE_LOCK_ERRORS = (
    "already running", "profile appears to be in use", "profile_lock",
    "singleton", "locked the profile", "profile in use", "target closed",
)


def _clear_profile_lock(path: Path) -> int:
    """删除 profile 目录里的 Singleton 锁文件，返回删掉的个数。"""
    removed = 0
    for name in _PROFILE_LOCK_FILES:
        f = path / name
        try:
            if f.exists() or f.is_symlink():
                f.unlink()
                removed += 1
                log.info("清理 profile 锁文件 %s", f)
        except Exception as exc:  # noqa: BLE001
            log.warning("清理 %s 失败：%s", f, exc)
    return removed


def has_session_cookie(ctx) -> bool:
    """profile 里是否已有真正的登录 cookie。"""
    try:
        names = {c.get("name") for c in ctx.cookies()}
    except Exception:  # noqa: BLE001
        return False
    return bool(set(SESSION_COOKIE_NAMES) & names)


def has_session_cookie_on_disk(account_id: str) -> bool | None:
    """不启动浏览器，直接读 profile 里的 Cookies 数据库判断登录态。

    为什么需要：控制台查一次"是否已登录"就要起一个完整 Chromium，
    在 4G 机器上是纯粹的浪费（几百 MB 内存、几十秒）。Cookie 名是明文，
    直接只读 SQLite 判断即可，毫秒级、零内存开销。

    返回 True/False；数据库不存在或读不了（比如正被浏览器占用）返回 None，
    调用方据此回退到"起浏览器确认"。
    """
    import sqlite3

    base = profile_dir(account_id)
    candidates = (
        base / "Default" / "Network" / "Cookies",  # 新版 Chromium
        base / "Default" / "Cookies",              # 旧版
    )
    db = next((p for p in candidates if p.exists()), None)
    if db is None:
        return False
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
        try:
            names = {row[0] for row in con.execute("SELECT name FROM cookies")}
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return None
    if not names:
        # 表读到了但一条都没有：可能刚被清空，按未登录处理
        return False
    return bool(set(SESSION_COOKIE_NAMES) & names)


# ---- 取消登录时直接结束浏览器（2026-12-07：点「重新开始」干等槽位的问题）----
def _iter_cmdlines():
    """产出 (pid, 命令行)。Linux 读 /proc；Windows 本机开发没有 /proc，产出空。"""
    root = Path("/proc")
    if not root.is_dir():
        return
    for entry in root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        yield int(entry.name), raw.replace(b"\0", b" ").decode("utf-8", "replace")


def find_browser_pids(account_id: str) -> list[int]:
    """命令行里带着该账号 profile 路径的进程。

    Playwright 启动持久化 Chromium 时必带 --user-data-dir=<profile>。
    用尾部边界（后面不能再跟路径名字符）而不是裸子串：账号 profile 目录名
    可能互为前缀（acc 与 acc-2），裸子串会把别人的浏览器也杀了。
    """
    needle = str(profile_path(account_id))
    me = os.getpid()
    pat = re.compile(re.escape(needle) + r"(?![A-Za-z0-9_-])")
    return [pid for pid, cmd in _iter_cmdlines() if pid != me and pat.search(cmd)]


def kill_browser(account_id: str, *, term_wait: float = 1.2) -> int:
    """直接结束该账号的浏览器进程，返回处理掉的进程数（没有则 0）。

    为什么取消登录不能只立个标志等旧线程自己收尾：cancel 从 Web 请求
    线程调用，Playwright sync 对象归旧浏览器线程所有，跨线程 close 是
    违规的；而旧线程要等当前 goto / wait_for_timeout（goto 最长 45 秒）
    返回才会走 finally 释放浏览器槽位——新会话就卡在"槽位被占用，等待
    空闲（最多 600 秒）"上干等（2026-12-07 用户现场）。

    杀掉浏览器进程后，旧线程挂着的 Playwright 调用立刻抛 TargetClosed，
    沿 finally 释放账号锁与槽位，新会话秒级进入。先 SIGTERM 让 Chromium
    优雅退出、把 profile 落盘，超时才 SIGKILL（sqlite 有日志回滚，不怕
    硬杀弄坏 Cookie 库）。
    """
    pids = find_browser_pids(account_id)
    if not pids:
        log.info("账号 %s 当前没有在跑的浏览器进程（还没开或已收尾）", account_id)
        return 0
    log.info("结束账号 %s 的旧浏览器进程 %s", account_id, pids)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as exc:
            log.debug("SIGTERM %d 失败：%s", pid, exc)
    if os.name != "posix":
        # Windows 的 os.kill(pid, 0) 也会真杀进程，做不了存活探测，发完即止
        return len(pids)
    end = time.monotonic() + term_wait
    while time.monotonic() < end:
        alive = []
        for pid in pids:
            try:
                os.kill(pid, 0)
            except OSError:
                continue
            alive.append(pid)
        if not alive:
            log.info("旧浏览器进程已退出 %s，槽位已释放", pids)
            return len(pids)
        time.sleep(0.1)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    log.info("旧浏览器进程没理会 SIGTERM，已强制结束 %s", pids)
    return len(pids)


@contextmanager
def open_browser(
    account_id: str,
    *,
    headless: bool = False,
    timeout_ms: int = 30000,
    wait: float | None = None,
):
    """打开持久化浏览器上下文。退出时确保落盘并关闭。

    headless 默认 False：抖音登录页有字节的安全 SDK 做环境检测
    （uc-secure-tool-detect / uc-secure-plugin-detect），无头模式下二维码不下发，
    页面只剩一个空框。容器里靠 Xvfb 提供虚拟显示，不要打开无头模式。

    SPARKFLOW_ENGINE=obscura 时走 Obscura headless 引擎（见 _open_obscura_browser），
    该模式下 headless 参数与显示层无意义（引擎本身无头，也不需要 Xvfb）。
    """
    if ENGINE == "obscura":
        with _open_obscura_browser(account_id, timeout_ms=timeout_ms, wait=wait) as ctx:
            yield ctx
        return

    from playwright.sync_api import sync_playwright

    if not headless:
        # 没有可用显示时 Chromium 会直接报 "Missing X server or $DISPLAY"，
        # 这里先把虚拟屏备好；serve_all.sh 已起过则直接复用。
        ensure_display()

    path = profile_dir(account_id)
    log.info("启动浏览器 profile=%s headless=%s display=%s",
             path, headless, os.environ.get("DISPLAY"))

    # 全局并发闸门：4G 主机上同时两个 Chromium 必挂，默认只放一个进来。
    # wait=0（只读检查）不排队，拿不到直接抛，由调用方当作"查不了"。
    if wait == 0:
        if not _BROWSER_SLOTS.acquire(blocking=False):
            raise RuntimeError("浏览器并发已满，只读检查跳过（wait=0）")
    else:
        # 排队前先探一下：拿不到槽位时先打一行日志再等，否则最长 600 秒静默，
        # 用户点「重新开始」看到的就是"日志不动"（2026-12-07 排障结论）。
        if not _BROWSER_SLOTS.acquire(blocking=False):
            log.info("浏览器槽位被占用，等待空闲（最多 %.0f 秒）…",
                     BROWSER_SLOT_WAIT_SECONDS)
            # 切片等待 + 每 15 秒报一次进度：取消登录后旧浏览器应该一两秒内
            # 被杀掉释放槽位，真出现长等从日志一眼可见，不再是一段黑箱。
            give_up_at = time.monotonic() + BROWSER_SLOT_WAIT_SECONDS
            acquired = False
            next_note = time.monotonic() + 15
            while time.monotonic() < give_up_at:
                if _BROWSER_SLOTS.acquire(timeout=1.0):
                    acquired = True
                    break
                now = time.monotonic()
                if now >= next_note:
                    log.info("仍在等浏览器空闲（已等 %.0f 秒，上限 %.0f 秒）…",
                             BROWSER_SLOT_WAIT_SECONDS - (give_up_at - now),
                             BROWSER_SLOT_WAIT_SECONDS)
                    next_note = now + 15
            if not acquired:
                raise RuntimeError(
                    f"等待浏览器空闲超过 {BROWSER_SLOT_WAIT_SECONDS:.0f} 秒"
                    f"（并发上限 {BROWSER_CONCURRENCY}）"
                )

    try:
        with account_lock(account_id, wait=wait), sync_playwright() as p:
            kwargs = dict(
                user_data_dir=str(path),
                headless=headless,
                viewport=VIEWPORT,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                # 不覆盖 UA：用 chromium 自带版本更自然，写死旧版本号反而像伪装。
                # 也不加任何隐藏自动化特征的开关——那属于规避检测，不做。
                # 只去掉 --enable-automation：它让浏览器多起一个 WebUI 渲染进程
                # 画"正受自动测试控制"提示条（实测 166MB），页面本身用不上。
                # 这不是隐藏特征，CDP 与 navigator.webdriver 行为都不变。
                ignore_default_args=["--enable-automation"],
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",  # 容器 /dev/shm 通常只有 64MB
                    "--window-position=0,0",
                    # 显式给窗口尺寸：不让 Chromium 按可用屏幕自行缩放到内容区
                    # 变小（Xvfb 1280x800 时实测内容区被压成 1080x675，
                    # 页面整体缩放后 Playwright 的点击坐标会偏移）。
                    "--window-size=1400,960",
                    # ---- 小内存（4G）主机专项 ----
                    # 实测（2026-12-04）：只加 --disable-gpu 仍会留下 123MB 的 GPU 进程，
                    # 必须连软件光栅化一起关掉，Xvfb 下纯 CPU 合成完全够用。
                    "--disable-gpu",
                    "--disable-software-rasterizer",
                    "--disable-gpu-compositing",
                    "--disable-accelerated-2d-canvas",
                    "--disable-accelerated-video-decode",
                    # GPU 逻辑并入浏览器进程：实测独立 gpu-process 占 127MB，
                    # 而我们只是做软件合成，没必要为它单开一个进程。
                    "--in-process-gpu",
                    # 抖音页面用不到的浏览器常驻服务和后台任务
                    "--disable-extensions",
                    "--disable-sync",
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-domain-reliability",
                    "--disable-client-side-phishing-detection",
                    "--disable-breakpad",
                    "--disable-crash-reporter",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--metrics-recording-only",
                    "--mute-audio",
                    # 删掉多余的 zygote / 渲染进程，限制 V8 堆
                    "--no-zygote",
                    # 只留一个渲染进程：实测抖音会额外开一个约 150MB 的渲染进程
                    # （站内 iframe/预渲染），单页抓取用不到隔离，合并省内存。
                    "--renderer-process-limit=1",
                    # 网络服务并回浏览器进程（新版 Chromium 可能已忽略，无副作用）
                    "--enable-features=NetworkServiceInProcess2",
                    # 堆上限 384 → 320：抓取只读文字，实测够用，GC 稍勤但省内存
                    "--js-flags=--max-old-space-size=320",
                    # 默认磁盘缓存 300MB+，落在持久卷上纯属浪费空间
                    "--disk-cache-size=67108864",
                    "--media-cache-size=8388608",
                    # 音频服务进程内化（独立 AudioService 实测 88MB）、关掉无 GPU 时无用的特性
                    "--disable-features=Translate,BackForwardCache,MediaRouter,"
                    "OptimizationHints,CalculateNativeWinOcclusion,"
                    "InterestFeedContentSuggestions,AcceptCHFrame,"
                    "AudioServiceOutOfProcess,Vulkan,UseChromeOSDirectVideoDecoder,"
                    "HardwareMediaKeyHandling,GlobalMediaControls",
                ],
            )
            try:
                ctx = p.chromium.launch_persistent_context(**kwargs)
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)
                # 1) Chromium profile 锁残留（上次异常退出）：清 Singleton 文件后重试。
                #    携程账号实测报错 "Chromium is already running / profile appears to
                #    be in use by another Chromium process"，二维码因此是空白的。
                if any(k in msg.lower() for k in _PROFILE_LOCK_ERRORS):
                    n = _clear_profile_lock(path)
                    if n:
                        log.warning("浏览器因 profile 锁起不来（%s），已清理 %d 个锁文件后重试",
                                    msg.splitlines()[0][:120], n)
                        ctx = p.chromium.launch_persistent_context(**kwargs)
                    else:
                        raise
                # 2) 显示层出问题（僵尸 socket / Xvfb 被回收）：强清 + 重启虚拟显示重试。
                elif not headless and "Missing X server" in msg:
                    log.warning("浏览器起不来（%s），重启虚拟显示后重试", msg.splitlines()[0][:120])
                    ensure_display(force=True)
                    ctx = p.chromium.launch_persistent_context(**kwargs)
                else:
                    raise

            ctx.set_default_timeout(timeout_ms)

            # 视口自检：Xvfb 屏幕小于浏览器窗口时，Chromium 会把页面缩放到
            # 可用区域（实测 1280x800 屏 → 内容区 1080x675），此后 Playwright
            # 按 1280x800 算出的点击坐标全部偏移，表现为"点击成功但页面不动"。
            # 这里把真实视口打出来，出问题不用再靠截图猜。
            try:
                if ctx.pages:
                    info = ctx.pages[0].evaluate(
                        "() => ({w: innerWidth, h: innerHeight,"
                        " dpr: devicePixelRatio,"
                        " scale: (window.visualViewport && visualViewport.scale) || 1})"
                    )
                    if (
                        info.get("w") != VIEWPORT["width"]
                        or info.get("h") != VIEWPORT["height"]
                        or abs(float(info.get("scale") or 1) - 1) > 0.01
                    ):
                        log.warning("视口自检异常 %s（预期 %s），点击坐标可能偏移",
                                    info, VIEWPORT)
                    else:
                        log.info("视口自检正常 %s", info)
            except Exception:  # noqa: BLE001
                log.debug("视口自检失败", exc_info=True)

            # 浏览器自带的 WebUI（chrome:// 设置页之类）会单开一个渲染进程，
            # 实测 165MB。抓取只用抖音页面，把这类页关掉。
            try:
                urls = [pg.url for pg in ctx.pages]
                log.info("初始页面：%s", urls)
                for pg in list(ctx.pages):
                    if pg.url.startswith("chrome://"):
                        pg.close()
                        log.info("已关闭内置 WebUI 页面 %s", pg.url)
            except Exception:  # noqa: BLE001
                log.debug("清理初始页面失败", exc_info=True)

            try:
                yield ctx
            finally:
                try:
                    ctx.close()
                except Exception:  # 关闭失败不应影响已经拿到的结果
                    log.warning("浏览器关闭异常", exc_info=True)
    finally:
        _BROWSER_SLOTS.release()
