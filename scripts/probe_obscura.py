"""Obscura 引擎探针（分支 obscura-engine）：验证 headless 引擎能否过抖音的环境检测。

这个分支把 SPARKFLOW_ENGINE=obscura 时的浏览器后端换成了 Obscura
（Rust headless 引擎 + V8，CDP 接入）。核心风险：抖音登录页的字节安全 SDK
此前实测在无头环境下不下发二维码。本探针走真实的 open_browser 代码路径
（即替换后的后端），验证：

    1. obscura serve 能拉起、Playwright connect_over_cdp 能连上；
    2. www.douyin.com 能正常打开（标题 / im-entry 存在）；
    3. 登录二维码是否下发（<=150px 的小图不算，取 naturalWidth>150 的 data 图）。

用法（本机，工程根目录）：
    SPARKFLOW_ENGINE=obscura \\
    SPARKFLOW_OBSCURA_BIN=local-test/obscura/obscura.exe \\
    SPARKFLOW_PROFILE_ROOT=local-test/obscura-profile \\
    PYTHONPATH=app python scripts/probe_obscura.py --out local-test/obscura-shots

退出码：
    0  全部通过（页面打开且二维码渲染）
    2  二维码未在限定时间内出现
    4  页面 / 引擎启动失败
"""
from __future__ import annotations

import argparse
import base64
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

HOME_URL = "https://www.douyin.com/jingxuan"
LOGIN_URL = "https://www.douyin.com/?modal_id=login"


def _log(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def _shot(ctx, page, path: str) -> None:
    try:
        cdp = ctx.new_cdp_session(page)
        data = cdp.send("Page.captureScreenshot", {"format": "png"})
        with open(path, "wb") as f:
            f.write(base64.b64decode(data["data"]))
        _log("截图已写入", path, os.path.getsize(path), "bytes")
    except Exception as exc:  # noqa: BLE001
        _log("截图失败", type(exc).__name__, str(exc)[:200])


def _qr_present(page) -> tuple[bool, str]:
    """页面上是否有我们发出的登录二维码（naturalWidth>150 的 data 图）。

    与 core/douyin/login.py 同一判据：头像/小图标也是 data URL，按尺寸过滤。
    """
    try:
        boxes = page.evaluate(
            """() => Array.from(document.querySelectorAll('img[src^="data:image"]'))
                   .filter(i => i.naturalWidth > 150)
                   .map(i => ({w: i.naturalWidth, h: i.naturalHeight}))"""
        )
        if boxes:
            return True, f"{boxes[0]['w']}x{boxes[0]['h']}"
    except Exception as exc:  # noqa: BLE001
        return False, f"eval failed: {type(exc).__name__} {str(exc)[:120]}"
    return False, ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="local-test/obscura-shots")
    ap.add_argument("--qr-wait", type=int, default=60)
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    from core.douyin.session import ENGINE, open_browser

    _log("引擎 =", ENGINE, "| obscura bin =", os.getenv("SPARKFLOW_OBSCURA_BIN"))
    if ENGINE != "obscura":
        _log("警告：SPARKFLOW_ENGINE 未设为 obscura，本探针测的是 chromium 路径")

    try:
        ctx_cm = open_browser("obscura-probe", headless=False, wait=0)
    except Exception as exc:
        _log("浏览器/引擎启动失败：", type(exc).__name__, str(exc)[:200])
        return 4

    with ctx_cm as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            _log("首页加载失败：", type(exc).__name__, str(exc)[:200])
            _shot(ctx, page, os.path.join(args.out, "0_home_fail.png"))
            return 4
        _log("首页标题：", page.title()[:60])

        # 环境指纹
        fp = page.evaluate(
            "() => ({ua: navigator.userAgent, webdriver: navigator.webdriver,"
            " lang: navigator.language, dpr: window.devicePixelRatio,"
            " w: window.innerWidth, h: window.innerHeight})"
        )
        _log("指纹：", fp)
        time.sleep(3)
        try:
            n = page.locator('[data-e2e="im-entry"]').count()
        except Exception:  # noqa: BLE001
            n = -1
        _log("im-entry 数量：", n)
        _shot(ctx, page, os.path.join(args.out, "1_home.png"))

        # 登录弹窗 + 等二维码
        try:
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            _log("登录页加载失败：", type(exc).__name__, str(exc)[:200])
        deadline = time.time() + args.qr_wait
        ok, size = False, ""
        while time.time() < deadline:
            ok, size = _qr_present(page)
            if ok:
                break
            time.sleep(2)
        _shot(ctx, page, os.path.join(args.out, "2_login.png"))
        if ok:
            _log("二维码已渲染：", size, "→ 引擎通过了环境检测（本项）")
            return 0
        _log(f"{args.qr_wait} 秒内未出现二维码 → 无头引擎被抖音安全 SDK 拦截（本项）")
        return 2


if __name__ == "__main__":
    sys.exit(main())
