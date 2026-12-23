"""回归：扫码登录成功后前端必须自动刷新账号状态，不能等用户手动 F5。"""
import re
from pathlib import Path

APP_JS = Path(__file__).resolve().parents[1] / "app" / "webui" / "static" / "app.js"


def _finish_qr_body() -> str:
    src = APP_JS.read_text(encoding="utf-8")
    m = re.search(r"function finishQr\(text, ok\)\s*\{", src)
    assert m, "找不到 finishQr 函数"
    start = m.end()
    depth = 1
    i = start
    while i < len(src) and depth:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
        i += 1
    return src[start:i]


def test_success_branch_refreshes_status_and_settings():
    body = _finish_qr_body()
    assert "if (ok)" in body, "成功分支应由 ok 参数控制"
    assert "loadStatus()" in body, "登录成功后必须刷新顶部状态"
    assert "loadSettings()" in body, "登录成功后必须刷新账号登录态/设置"


def test_success_branch_still_closes_modal():
    body = _finish_qr_body()
    assert "qrModal" in body and "hidden" in body, "登录成功后仍要收起二维码弹窗"


def _render_picker_body() -> str:
    src = APP_JS.read_text(encoding="utf-8")
    m = re.search(r"function renderAccountPicker\(\)\s*\{", src)
    assert m, "找不到 renderAccountPicker 函数"
    start = m.end()
    depth = 1
    i = start
    while i < len(src) and depth:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
        i += 1
    return src[start:i]


def test_picker_disables_login_when_no_accounts():
    body = _render_picker_body()
    empty_branch = body.split("return;")[0]
    assert "$('#login').disabled = true" in empty_branch, "没有账号时必须置灰扫码登录"
    assert "新建账号" in empty_branch, "新装零账号时要提示去哪里建账号"


def test_picker_reenables_login_when_accounts_exist():
    """回归 0.2.0-29：删光账号再新建后，扫码登录必须立刻可点，而不是等刷新页面。"""
    body = _render_picker_body()
    after_guard = body.split("return;")[-1]
    assert "$('#login').disabled = false" in after_guard, (
        "有账号时必须把扫码登录解锁；只在空分支里置灰、非空分支不复位，"
        "会导致新建账号后按钮仍是灰的，只能刷新页面"
    )


def test_login_button_confirms_and_sends_relogin():
    """已有登录态时点扫码必须先确认、带 relogin=true（2026-12-23 降级恢复入口）。

    不带 relogin 的话，后端见旧 cookie 直接回「已有登录态，无需扫码」，
    二维码根本出不来——恢复动作会被自己的登录态检查堵死。
    """
    src = APP_JS.read_text(encoding="utf-8")
    m = re.search(
        r"\$\('#login'\)\.addEventListener\('click'.*?openQrModal\(sess\);",
        src,
        re.S,
    )
    assert m, "找不到扫码登录按钮的点击处理"
    body = m.group(0)
    assert "window.confirm" in body, "清旧会话前必须先跟用户确认"
    assert "relogin=true&force=true" in body, "已登录时必须带 relogin 参数"
