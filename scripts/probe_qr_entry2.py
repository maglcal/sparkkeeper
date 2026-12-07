"""探测 v2：有头模式（与容器一致），补 A/B 无效的问题。

A2. 登录页·图片放行：弹层开吗？码出吗？图片请求多少？
B2. 登录页·图片全拦：码（data:）还出吗？——决定"登录页也拦图片"能不能做
C2. user/self·图片放行：弹层自动开吗？im-entry 在吗？图片请求多少（重量对比）
每步结束存截图到 %TEMP%\\sk-probe\\，只读浏览不登录。
"""
from __future__ import annotations

import json
import os
import pathlib
import time

from playwright.sync_api import sync_playwright

LOGIN_URL = "https://www.douyin.com/?modal_id=login"
USER_URL = "https://www.douyin.com/user/self?from_tab_name=main&showTab=recommend"
OUT = pathlib.Path(os.environ.get("TEMP", "/tmp")) / "sk-probe"
OUT.mkdir(parents=True, exist_ok=True)
DIALOG_HINT = "扫码登录"


def _route_factory(block_images: bool):
    def _route(route):
        r = route.request
        rt = r.resource_type
        if rt in ("media", "video", "audio", "font"):
            route.abort()
        elif rt == "image" and block_images:
            route.abort()
        else:
            route.continue_()

    return _route


def _shot(page, name: str) -> str:
    path = OUT / f"{name}.png"
    try:
        page.screenshot(path=str(path), timeout=8000, full_page=False)
        return str(path)
    except Exception as exc:  # noqa: BLE001
        return f"截图失败 {type(exc).__name__}"


def _scan_qr(page) -> dict:
    try:
        return page.evaluate(
            """() => {
            const out = {qr_data: null, big_http: []};
            for (const im of document.querySelectorAll('img')) {
                const s = im.getAttribute('src') || '';
                const w = im.naturalWidth || 0, h = im.naturalHeight || 0;
                if (s.startsWith('data:image') && Math.min(w, h) >= 150) {
                    out.qr_data = {w, h};
                    break;
                }
            }
            if (!out.qr_data) {
                for (const im of document.querySelectorAll('img')) {
                    const r = im.getBoundingClientRect();
                    const s = im.getAttribute('src') || '';
                    if (r.width >= 100 && r.height >= 100 && r.width < 600
                        && !s.startsWith('data:')) {
                        out.big_http.push({src: s.slice(0, 120),
                                           w: im.naturalWidth, h: im.naturalHeight});
                    }
                }
                out.big_http = out.big_http.slice(0, 4);
            }
            return out;
        }"""
        )
    except Exception as exc:  # noqa: BLE001
        return {"err": type(exc).__name__}


def probe(name: str, url: str, *, block_images: bool, wait_s: float = 70) -> dict:
    with sync_playwright() as p:
        b = p.chromium.launch(headless=False)  # 与容器一致：有头
        ctx = b.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        page.route("**/*", _route_factory(block_images))
        img_reqs: list[str] = []
        page.on(
            "request",
            lambda r: img_reqs.append(r.url) if r.resource_type == "image" else None,
        )
        t0 = time.time()
        nav_err = None
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            nav_err = type(exc).__name__
        nav_s = round(time.time() - t0, 1)

        dialog_at = None
        qr = None
        deadline = t0 + wait_s
        while time.time() < deadline:
            page.wait_for_timeout(1500)
            try:
                body = page.locator("body").inner_text(timeout=2500)
            except Exception:  # noqa: BLE001
                body = ""
            if dialog_at is None and DIALOG_HINT in body.replace(" ", ""):
                dialog_at = round(time.time() - t0, 1)
            if dialog_at is not None:
                qr = _scan_qr(page)
                if qr.get("qr_data") or qr.get("big_http") or qr.get("err"):
                    qr["elapsed_s"] = round(time.time() - t0, 1)
                    if qr.get("qr_data") or qr.get("err"):
                        break
        try:
            body_len = len(page.locator("body").inner_text(timeout=2500))
        except Exception:  # noqa: BLE001
            body_len = -1
        out = {
            "name": name,
            "block_images": block_images,
            "nav_s": nav_s,
            "nav_err": nav_err,
            "final_url": page.url[:110],
            "dialog_at_s": dialog_at,
            "qr": qr,
            "img_requests": len(img_reqs),
            "body_len": body_len,
            "im_entry": page.evaluate(
                "() => !!document.querySelector('[data-e2e=\\\"im-entry\\\"]')"
            ),
            "shot": _shot(page, name),
        }
        b.close()
        return out


def main() -> None:
    print("== A2 登录页·图片放行 ==", flush=True)
    print(json.dumps(probe("a2-login-images-on", LOGIN_URL, block_images=False),
                     ensure_ascii=False, indent=1), flush=True)
    print("== B2 登录页·图片全拦 ==", flush=True)
    print(json.dumps(probe("b2-login-images-off", LOGIN_URL, block_images=True),
                     ensure_ascii=False, indent=1), flush=True)
    print("== C2 user/self·图片放行 ==", flush=True)
    print(json.dumps(probe("c2-user-images-on", USER_URL, block_images=False),
                     ensure_ascii=False, indent=1), flush=True)


if __name__ == "__main__":
    main()
