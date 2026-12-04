"""Obscura 登录链路根因诊断（分支 obscura-engine）。

探针 probe_obscura.py 已确认二维码不下发；本脚本回答「卡在哪一层」：

    1. 控制台错误 / 页面异常（SDK 是否在客户端就放弃了）；
    2. 网络请求面（passport / 安全 SDK 端点是否被调、返回什么状态码）；
    3. 环境暴露面对比（同一组探针在 Obscura 下的取值，供与 Chromium 对照），
       只列事实差异，不做任何伪装。

用法（工程根目录，环境变量同 probe_obscura.py）：
    SPARKFLOW_ENGINE=obscura SPARKFLOW_OBSCURA_BIN=... \\
    PYTHONPATH=app python scripts/diag_obscura_login.py

退出码：0 完成（结论看输出）。
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

LOGIN_URL = "https://www.douyin.com/?modal_id=login"

# 关注的端点关键词：登录二维码 + 字节安全 SDK
INTEREST = ("passport", "uc-secure", "secsdk", "verify", "qrcode", "login", "captcha")


def _log(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def main() -> int:
    from core.douyin.session import ENGINE, open_browser

    _log("引擎 =", ENGINE)
    out_name = f"local-test/obscura-shots/diag_requests_{ENGINE}.json"

    console_msgs: list[str] = []
    page_errors: list[str] = []
    requests: list[dict] = []

    with open_browser("obscura-probe", headless=False, wait=0) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        page.on("console", lambda m: console_msgs.append(
            f"[{m.type}] {m.text[:220]}"))
        page.on("pageerror", lambda e: page_errors.append(str(e)[:220]))

        def _on_request(req):
            try:
                requests.append({"url": req.url, "method": req.method,
                                 "type": req.resource_type})
            except Exception:  # noqa: BLE001
                pass

        def _on_response(resp):
            for r in requests:
                if r["url"] == resp.url and "status" not in r:
                    r["status"] = resp.status
                    break
            # 抓登录策略/二维码相关响应体（对照成功路径用）
            low = resp.url.lower()
            if any(k in low for k in ("guiding_strategy", "get_qrcode", "passport")):
                try:
                    bodies.setdefault(resp.url, resp.text()[:4000])
                except Exception as exc:  # noqa: BLE001
                    bodies.setdefault(resp.url, f"<body unavailable: {type(exc).__name__}>")

        bodies: dict[str, str] = {}
        try:
            page.on("request", _on_request)
            page.on("response", _on_response)
        except Exception as exc:  # noqa: BLE001
            _log("警告：request/response 事件不可用（CDP 子集限制）：", str(exc)[:120])

        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        _log("登录页已打开，观察 40 秒……")
        time.sleep(40)

        # ---- 环境暴露面（事实记录，与 Chromium 对照用）----
        fp = page.evaluate(
            """() => {
                const out = {};
                out.webdriver = navigator.webdriver;
                out.languages = JSON.stringify(navigator.languages);
                out.plugins = navigator.plugins.length;
                out.hardwareConcurrency = navigator.hardwareConcurrency;
                out.deviceMemory = (navigator.deviceMemory !== undefined) ? navigator.deviceMemory : 'undefined';
                out.hasChrome = (window.chrome !== undefined);
                out.permissions = (navigator.permissions !== undefined) ? 'yes' : 'undefined';
                let gl = null;
                try {
                    const c = document.createElement('canvas');
                    gl = c.getContext('webgl') || c.getContext('experimental-webgl');
                } catch (e) { out.webgl = 'error:' + e; }
                if (gl) {
                    const dbg = gl.getExtension('WEBGL_debug_renderer_info');
                    out.webgl = dbg ? String(gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL)) : 'no-debug-ext';
                } else if (out.webgl === undefined) { out.webgl = 'null'; }
                try { out.notification = (Notification !== undefined) ? Notification.permission : 'undefined'; } catch (e) { out.notification = 'error'; }
                try { out.mediaDevices = (navigator.mediaDevices !== undefined) ? 'yes' : 'undefined'; } catch (e) { out.mediaDevices = 'error'; }
                try { out.fontsCheck = (document.fonts !== undefined) ? 'yes' : 'undefined'; } catch (e) { out.fontsCheck = 'error'; }
                return out;
            }"""
        )
        _log("== 环境暴露面（Obscura）==")
        for k, v in fp.items():
            _log(f"  {k} = {v}")

    _log("== 控制台消息（%d 条，取最后 30）==" % len(console_msgs))
    for m in console_msgs[-30:]:
        _log("  ", m)
    _log("== 页面异常（%d 条）==" % len(page_errors))
    for e in page_errors[:20]:
        _log("  ", e)

    interesting = [r for r in requests if any(k in r["url"].lower() for k in INTEREST)]
    _log("== 关注端点请求（%d/%d 条）==" % (len(interesting), len(requests)))
    for r in interesting[:40]:
        _log("  ", r.get("status", "---"), r.get("method", "?"), r["url"][:160])

    with open(out_name, "w", encoding="utf-8") as f:
        json.dump({"fingerprint": fp, "console": console_msgs,
                   "page_errors": page_errors, "requests": requests,
                   "bodies": bodies},
                  f, ensure_ascii=False, indent=1)
    _log("原始数据已存", out_name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
