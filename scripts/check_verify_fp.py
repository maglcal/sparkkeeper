"""用真实页面验证"二次验证"判断：既不能漏，也不能误判。

为什么要跑这个：登录弹窗（手机号登录 tab）里本身就有一个「请输入验证码」框，
只看输入框会把正常等码页误判成验证页，前端于是把二维码藏起来、只推验证画面。
所以这里三段都测：真实登录页 → 应为 None；模拟验证页 → 应为 code；模拟手机确认 → phone。
"""
import json
import sys

from core.douyin import client
from core.douyin.login import LoginSession
from core.douyin.session import open_browser

OUT = sys.argv[1] if len(sys.argv) > 1 else "/out"

SMS_PAGE = """<html><body>
<div class="verify-modal">
  <h2>身份验证</h2>
  <p>验证码已发送至 138****0000</p>
  <input placeholder="请输入验证码" />
  <button>验证</button>
</div>
</body></html>"""

PHONE_PAGE = """<html><body>
<div class="confirm-box"><p>扫描成功</p><p>请在手机上确认登录</p></div>
</body></html>"""


def report(tag, sess, page):
    v = sess._detect_verify(page)
    print(f"[{tag}] verify={json.dumps(v, ensure_ascii=False)}")
    return v


def main() -> int:
    sess = LoginSession("probe-verify")
    result = {}
    with open_browser("probe-verify", headless=False) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(client.LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(18000)
        result["login"] = report("真实登录页", sess, page)
        qr_ok = sess._extract_qr(page)
        print("[真实登录页] 二维码可取 =", qr_ok)

        page.set_content(SMS_PAGE)
        page.wait_for_timeout(500)
        result["sms"] = report("模拟短信验证页", sess, page)

        page.set_content(PHONE_PAGE)
        page.wait_for_timeout(500)
        result["phone"] = report("模拟手机确认页", sess, page)

        with open(f"{OUT}/verify_fp.json", "w", encoding="utf-8") as fh:
            json.dump({"result": result, "qr": qr_ok}, fh, ensure_ascii=False, indent=1)

    ok = result["login"] is None and result["sms"] and result["sms"]["kind"] == "code" \
        and result["phone"] and result["phone"]["kind"] == "phone"
    print("RESULT", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
