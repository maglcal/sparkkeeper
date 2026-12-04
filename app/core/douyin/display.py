"""虚拟显示（Xvfb）管理。

为什么需要：抖音登录页有字节的安全 SDK 做环境检测，无头模式下二维码根本不下发，
页面只剩一个空框（实测 `uc-secure-tool-detect` / `uc-secure-plugin-detect`）。
所以容器里必须跑"有头"Chromium，而容器没有物理显示器，只能用 Xvfb 开一块虚拟屏。

这里做三件事：
1. 幂等启动 Xvfb：serve_all.sh 已经起过的就直接复用，不重复拉进程；
2. 修一个非 root 下的坑：Xvfb 自己建不出 /tmp/.X11-unix，会报
   `_XSERVTransmkdir: ERROR: euid != 0`，必须先由我们建好；
3. 等 X socket 真正出现再放行，避免浏览器抢在 X 就绪前启动而失败。
"""
from __future__ import annotations

import atexit
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from utils.logging import get_logger

log = get_logger("douyin.display")

X11_SOCKET_DIR = Path("/tmp/.X11-unix")
DISPLAY_CANDIDATES = (":99", ":98", ":97")
READY_TIMEOUT_SECONDS = 20.0

_guard = threading.Lock()
_process: subprocess.Popen | None = None
_owned_display: str | None = None


def _socket_path(display: str) -> Path:
    # ":99" -> /tmp/.X11-unix/X99
    return X11_SOCKET_DIR / ("X" + display.lstrip(":"))


def _connect_ok(addr: str) -> bool:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(0.6)
    try:
        sock.connect(addr)
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _display_alive(display: str) -> bool:
    """**真连一次**才算活着。

    只看 socket 文件存不存在会踩坑：容器 restart 会保留可写层，Xvfb 进程被杀了，
    但 /tmp/.X11-unix/X99 这个 socket 文件还留在原地。按文件判断就会误认为
    "显示可用"，随后 Chromium 报 Missing X server 直接失败。
    """
    path = str(_socket_path(display))
    return _connect_ok(path) or _connect_ok("\0" + path)  # 后者是抽象命名空间


def _clear_stale(display: str) -> None:
    """清掉上一轮遗留的 socket 与锁文件，否则 Xvfb 会认为该显示号已被占用。"""
    for p in (_socket_path(display), Path(f"/tmp/.X{display.lstrip(':')}-lock")):
        try:
            if p.exists() or p.is_symlink():
                p.unlink()
                log.info("清理僵尸文件 %s", p)
        except OSError as exc:  # noqa: PERF203
            log.warning("清理 %s 失败：%s", p, exc)


def _prepare_socket_dir() -> None:
    """非 root 下 Xvfb 无法自建该目录，必须先建好并放开权限。"""
    try:
        X11_SOCKET_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(X11_SOCKET_DIR, 0o1777)
    except OSError as exc:  # 权限不足时只能寄希望于它已存在
        log.warning("准备 %s 失败：%s", X11_SOCKET_DIR, exc)


def _spawn(display: str) -> subprocess.Popen:
    # 1280x800 够私信浮层用；分辨率越大，Chromium 合成的图层位图越大。
    # 屏幕必须比浏览器窗口大一圈：Xvfb 只有 1280x800 时，Chromium 的窗口
    # 放不下，内容区被压成 1080x675 并整体缩放，Playwright 按 1280x800 算出的
    # 点击坐标随之偏移——表现为"点击成功但页面不动"。加大屏幕即可避免缩放。
    cmd = ["Xvfb", display, "-screen", "0", "1600x1000x24", "-nolisten", "tcp"]
    log.info("启动 Xvfb %s", " ".join(cmd))
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # 不跟随父进程信号，避免被顺手带走
    )

    deadline = time.time() + READY_TIMEOUT_SECONDS
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Xvfb {display} 启动后立即退出（returncode={proc.returncode}）")
        if _display_alive(display):
            log.info("Xvfb %s 就绪（socket %s）", display, _socket_path(display))
            return proc
        time.sleep(0.3)

    # 少数环境只监听抽象套接字，没有文件系统 socket；进程还活着就先放行
    if _socket_path(display).exists():
        return proc
    raise RuntimeError(f"Xvfb {display} 在 {READY_TIMEOUT_SECONDS:.0f} 秒内未就绪")


def _cleanup() -> None:
    global _process
    if _process is not None and _process.poll() is None:
        try:
            _process.terminate()
            _process.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        log.info("Xvfb 已停止")
    _process = None


atexit.register(_cleanup)


def ensure_display(*, force: bool = False) -> str:
    """保证有一个可用的 X 显示，返回 DISPLAY 值。

    已有可用显示（例如 serve_all.sh 起的）时直接复用，不重复启动。
    force=True 用于"连接失败后的兜底重来"：清掉僵尸文件、强杀自己起的 Xvfb、重新拉一个。
    Windows / macOS 有原生窗口系统，不需要也不需要 Xvfb，直接放行。
    """
    global _process, _owned_display

    if sys.platform not in ("linux", "linux2"):
        return os.environ.get("DISPLAY", "native")

    with _guard:
        current = os.environ.get("DISPLAY")
        if current and not force and _display_alive(current):
            return current

        if current and not force:
            # serve_all.sh 可能刚拉起 Xvfb，给一点时间让 socket 真正能连上
            for _ in range(20):
                time.sleep(0.25)
                if _display_alive(current):
                    log.info("复用启动中的显示 %s", current)
                    return current
            log.warning("DISPLAY=%s 连不上（可能是上一轮残留的 socket），重新准备", current)

        if shutil.which("Xvfb") is None:
            raise RuntimeError(
                "镜像里没有 Xvfb，无法提供虚拟显示；抖音登录必须使用有头浏览器"
            )

        _prepare_socket_dir()

        # 自己起的进程失效了（被 OOM 杀掉、容器 restart 等）就重建
        if _process is not None and _process.poll() is not None:
            log.warning("之前的 Xvfb 已退出，重新启动")
            _process = None
        if force and _process is not None:
            _cleanup()

        if _process is None:
            last_exc: Exception | None = None
            for display in DISPLAY_CANDIDATES:
                if not force and _display_alive(display):
                    # 别人已经在这个号上跑着，直接用
                    os.environ["DISPLAY"] = display
                    _owned_display = None
                    log.info("复用已存在的显示 %s", display)
                    return display
                _clear_stale(display)
                try:
                    _process = _spawn(display)
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    log.warning("显示 %s 启动失败：%s", display, exc)
                    continue
                os.environ["DISPLAY"] = display
                _owned_display = display
                return display
            raise RuntimeError(f"无法启动 Xvfb：{last_exc}")

        display = os.environ.get("DISPLAY") or DISPLAY_CANDIDATES[0]
        os.environ["DISPLAY"] = display
        return display


def display_status() -> dict:
    """给控制台展示用的只读状态。"""
    if sys.platform not in ("linux", "linux2"):
        return {
            "display": os.environ.get("DISPLAY", "native"),
            "ready": True,
            "owned": None,
            "native": True,
            "xvfbAvailable": False,
        }
    display = os.environ.get("DISPLAY")
    return {
        "display": display,
        "ready": bool(display and _display_alive(display)),
        "owned": _owned_display,
        "native": False,
        "xvfbAvailable": shutil.which("Xvfb") is not None,
    }
