"""把登录弹窗打开后，dump 页面文字 + 所有 input + verify 判定，用来对齐真实页面结构。"""
import json
import sys

from core.douyin import client
from core.douyin.login import LoginSession
from core.douyin.session import open_browser

OUT = sys.argv[1] if len(sys.argv) > 1 else "/out"
JS = """() => [...document.querySelectorAll('input')].slice(0, 40).map(e => {
  const r = e.getBoundingClientRect();
  const cs = getComputedStyle(e);
  return {
    type: e.type, ph: e.placeholder || '', name: e.name || '', id: e.id || '',
    vis: !!(r.width && r.height) && cs.visibility !== 'hidden' && cs.display !== 'none',
  };
})"""


def main() -> int:
    sess = LoginSession("probe-verify")
    with open_browser("probe-verify", headless=False) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(client.LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)
        sess._open_login_dialog(page)
        page.wait_for_timeout(12000)

        text = sess._page_text(page)
        rows = page.evaluate(JS)
        detail = {
            "text": text[:800],
            "inputs": rows,
            "hasCode": sess._has_code_input(page),
            "hasPhone": sess._has_phone_input(page),
            "qrPresent": sess._qr_present(page),
            "qrExtract": sess._extract_qr(page),
            "verify": sess._detect_verify(page),
        }
        print("hasCode=%s hasPhone=%s qrPresent=%s" % (
            detail["hasCode"], detail["hasPhone"], detail["qrPresent"]))
        print("verify=", json.dumps(detail["verify"], ensure_ascii=False))
        print("inputs=", json.dumps(rows, ensure_ascii=False))
        print("text=", text[:400].replace("\n", " | "))
        with open(f"{OUT}/inputs2.json", "w", encoding="utf-8") as fh:
            json.dump(detail, fh, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
