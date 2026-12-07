# -*- coding: utf-8 -*-
"""脏 profile 探测：带历史 cookie 时 user/self 是否还自动弹登录层。

用 launch_persistent_context（Playwright 正确 API），伪造少量抖音域 cookie，
观察：
  A) user/self 页是否弹层、最终落点 URL 是什么
  B) 不弹层时点右上角登录按钮能否开出弹层
截图存 %TEMP%\\sk-probe\\
"""
import os
import sys
import time

from playwright.sync_api import sync_playwright

OUT = os.path.join(os.environ.get("TEMP", "/tmp"), "sk-probe")
os.makedirs(OUT, exist_ok=True)

PROF = os.path.join(OUT, "dirty-profile")
os.makedirs(PROF, exist_ok=True)

ENTRY = "https://www.douyin.com/user/self?from_tab_name=main&showTab=recommend"


def run():
    results = []
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=PROF,
            headless=False,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        # 伪造历史痕迹：抖音域若干 cookie（含已失效 sessionid）
        cookies = [
            {"name": "sessionid", "value": "deadbeefdeadbeefdeadbeef", "domain": ".douyin.com", "path": "/"},
            {"name": "sessionid_ss", "value": "deadbeef", "domain": ".douyin.com", "path": "/"},
            {"name": "sid_guard", "value": "deadbeef|1700000000|604799|20260101000000", "domain": ".douyin.com", "path": "/"},
            {"name": "sid_tt", "value": "deadbeef", "domain": ".douyin.com", "path": "/"},
            {"name": "uid_tt", "value": "7418529630", "domain": ".douyin.com", "path": "/"},
            {"name": "uid_tt_ss", "value": "7418529630", "domain": ".douyin.com", "path": "/"},
            {"name": "ttwid", "value": "1|99999999999999999999999999999999999999", "domain": ".douyin.com", "path": "/"},
            {"name": "msToken", "value": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "domain": ".douyin.com", "path": "/"},
            {"name": "odin_tt", "value": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef", "domain": ".douyin.com", "path": "/"},
            {"name": "passport_csrf_token", "value": "0000000000000000000000000000000000000000", "domain": ".douyin.com", "path": "/"},
        ]
        ctx.add_cookies(cookies)

        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # ---- A) user/self 直达 ----
        try:
            page.goto(ENTRY, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            results.append(f"A goto error: {e}")
        time.sleep(8)
        url_a = page.url
        login_visible = False
        for sel in ['[data-e2e="login-panel"]', '[data-e2e="login-qr"]',
                    '[data-e2e="login-button"]', 'text=扫码登录']:
            try:
                if page.locator(sel).first.is_visible(timeout=1000):
                    login_visible = True
                    results.append(f"A dialog hit: {sel}")
                    break
            except Exception:
                pass
        shot_a = os.path.join(OUT, "dirty-a-user-self.png")
        page.screenshot(path=shot_a, full_page=False)
        results.append(f"A url={url_a} dialog_visible={login_visible} shot={shot_a}")

        # ---- B) 没弹层 → 点右上角登录 ----
        if not login_visible:
            clicked = False
            for sel in ['[data-e2e="login-button"]', 'button:has-text("登录")']:
                try:
                    loc = page.locator(sel).first
                    if loc.is_visible(timeout=1000):
                        loc.click(timeout=3000)
                        clicked = True
                        results.append(f"B clicked {sel}")
                        break
                except Exception as e:
                    results.append(f"B click fail {sel}: {e}")
            time.sleep(6)
            url_b = page.url
            vis_b = False
            for sel in ['[data-e2e="login-panel"]', '[data-e2e="login-qr"]', 'text=扫码登录']:
                try:
                    if page.locator(sel).first.is_visible(timeout=1000):
                        vis_b = True
                        results.append(f"B dialog hit: {sel}")
                        break
                except Exception:
                    pass
            shot_b = os.path.join(OUT, "dirty-b-after-click.png")
            page.screenshot(path=shot_b, full_page=False)
            results.append(f"B clicked={clicked} url={url_b} dialog_visible={vis_b} shot={shot_b}")

        ctx.close()

    print("\n".join(results))
    return 0


if __name__ == "__main__":
    sys.exit(run())
