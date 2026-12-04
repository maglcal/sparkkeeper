"""容器自检：验证 Xvfb + 有头 Chromium 能否正常打开抖音并拿到登录二维码。

用途：部署到 NAS 后怀疑"浏览器起不来 / 二维码不显示"时，进容器跑这个脚本，
它会输出环境指纹、网络连通性、二维码是否渲染，并把截图落到 /out（或 --out 指定目录）。

用法（容器内）：
    python /app/scripts/probe_container.py --out /app/var/probe

退出码：
    0  全部通过（能开页面且二维码已渲染）
    2  二维码未在限定时间内出现
    3  Xvfb 启动失败
    4  Chromium 启动失败
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time

DISPLAY = ":99"
HOME_URL = "https://www.douyin.com/jingxuan"
LOGIN_URL = "https://www.douyin.com/?modal_id=login"


def _log(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def _shot(ctx, page, path: str) -> None:
    """用 CDP 截图。

    不用 page.screenshot()：它会等 document.fonts.ready，抖音页面字体是持续加载的，
    实测固定 30 秒超时。
    """
    try:
        cdp = ctx.new_cdp_session(page)
        data = cdp.send("Page.captureScreenshot", {"format": "png"})
        with open(path, "wb") as f:
            f.write(base64.b64decode(data["data"]))
        _log("截图已写入", path, os.path.getsize(path), "bytes")
    except Exception as exc:  # noqa: BLE001
        _log("截图失败", type(exc).__name__, str(exc)[:160])


def display_ok(display: str = DISPLAY) -> bool:
    """真连一次 X socket 才算可用。

    只看文件存在会踩坑：容器 restart 后 Xvfb 进程没了，但 socket 文件还留着，
    按文件判断会误认为"显示可用"，浏览器随后报 Missing X server。
    """
    import socket as _socket

    path = "/tmp/.X11-unix/X" + display.lstrip(":")
    for addr in (path, "\0" + path):
        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        s.settimeout(0.6)
        try:
            s.connect(addr)
            return True
        except OSError:
            continue
        finally:
            s.close()
    return False


def start_xvfb() -> subprocess.Popen:
    # 非 root 用户下 Xvfb 无法自建 /tmp/.X11-unix，报 euid != 0，必须先建好
    os.makedirs("/tmp/.X11-unix", exist_ok=True)
    try:
        os.chmod("/tmp/.X11-unix", 0o1777)
    except OSError:
        pass

    proc = subprocess.Popen(
        ["Xvfb", DISPLAY, "-screen", "0", "1440x900x24", "-nolisten", "tcp"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    os.environ["DISPLAY"] = DISPLAY
    for _ in range(40):
        time.sleep(0.5)
        if proc.poll() is not None:
            out = proc.stdout.read().decode("utf-8", "replace")[:400] if proc.stdout else ""
            _log("Xvfb 提前退出：", out)
            sys.exit(3)
        if os.path.exists("/tmp/.X11-unix/X99"):
            return proc
    _log("警告：未见到 X socket，继续尝试（部分环境走抽象套接字）")
    return proc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/out", help="截图输出目录")
    ap.add_argument("--qr-wait", type=int, default=60, help="等待二维码出现的秒数")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    # serve_all.sh 往往已经起过 Xvfb，能连上就复用，别重复启动（会报 already active）
    xvfb = None
    if display_ok():
        os.environ["DISPLAY"] = DISPLAY
        _log("复用已有显示", DISPLAY)
    else:
        xvfb = start_xvfb()
        _log("Xvfb 就绪 pid=%s display=%s" % (xvfb.pid, DISPLAY))

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        _log("playwright 不可用", type(exc).__name__, str(exc)[:160])
        if xvfb is not None:
            xvfb.terminate()
        return 4

    fails: list = []
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(
                    headless=False, args=["--no-sandbox", "--disable-dev-shm-usage"]
                )
            except Exception as exc:  # noqa: BLE001
                _log("Chromium 启动失败", type(exc).__name__, str(exc)[:240])
                return 4
            _log("chromium", browser.version)

            ctx = browser.new_context(
                viewport={"width": 1440, "height": 900},
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
            )
            page = ctx.new_page()
            page.set_default_timeout(20000)
            page.on("requestfailed", lambda r: fails.append((r.url[:100], str(r.failure)[:70])))

            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            _log("首页标题:", page.title())
            _log("私信入口数量:", page.locator('[data-e2e="im-entry"]').count())
            _shot(ctx, page, os.path.join(args.out, "01_home.png"))

            env = page.evaluate(
                """() => {
                const c = document.createElement('canvas');
                const gl = c.getContext('webgl');
                const dbg = gl && gl.getExtension('WEBGL_debug_renderer_info');
                return {
                    ua: navigator.userAgent,
                    webgl: !!gl,
                    renderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : null,
                    screen: [screen.width, screen.height],
                    memory: navigator.deviceMemory,
                };
            }"""
            )
            _log("环境:", json.dumps(env, ensure_ascii=False))

            # 打开登录弹窗，轮询二维码。实测约 8~10 秒才渲染，过早截图会得到空框。
            # 网络被挤占时可能一直出不来，所以每 25 秒重载一次页面重试，而不是一次判死。
            qr = None
            deadline = time.time() + args.qr_wait
            attempt = 0
            while time.time() < deadline and qr is None:
                attempt += 1
                page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2500)

                has_scan = page.evaluate(
                    "() => document.body.innerText.includes('扫码登录')"
                )
                if not has_scan:
                    # 直接带 modal 参数进来偶尔不弹窗，回退成点登录按钮
                    for sel in ('[data-e2e="login-button"]', 'button:has-text("登录")'):
                        try:
                            el = page.query_selector(sel)
                            if el and el.is_visible():
                                el.click(timeout=6000)
                                page.wait_for_timeout(2500)
                                break
                        except Exception:  # noqa: BLE001
                            continue

                round_deadline = min(deadline, time.time() + 25)
                while time.time() < round_deadline:
                    page.wait_for_timeout(2000)
                    sizes = page.evaluate(
                        """() => [...document.querySelectorAll('img')]
                            .filter(e => (e.src || '').startsWith('data:image'))
                            .map(e => [e.naturalWidth, e.naturalHeight])
                            .filter(([w, h]) => w > 150 && h > 150)"""
                    )
                    if sizes:
                        qr = sizes[0]
                        break
                if qr is None:
                    _log("第 %d 轮未取到二维码，重载重试" % attempt)

            _shot(ctx, page, os.path.join(args.out, "02_login.png"))
            _log("二维码:", "已渲染 %s" % (qr,) if qr else "未出现")

            if fails:
                _log("失败请求前 5 条:")
                for u, f in fails[:5]:
                    _log("  ", u, f)

            ctx.close()
            browser.close()
    finally:
        if xvfb is not None:
            xvfb.terminate()

    _log("DONE")
    return 0 if qr else 2


if __name__ == "__main__":
    sys.exit(main())
