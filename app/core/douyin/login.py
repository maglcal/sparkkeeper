"""扫码登录：后台起一个有头浏览器（Xvfb），把二维码抽成 PNG 给前端显示。

为什么必须有头：抖音登录页有字节的安全 SDK 做环境检测，无头模式下二维码
根本不下发，页面只剩一个空框。容器里用 Xvfb 提供虚拟显示（见 display.py）。

几个实测结论，决定了这里的写法：
- 二维码是 `img[src^="data:image"]` 的 base64 内联图（512×512），不是 canvas；
- 它要等 8~16 秒才渲染，早截图只会拿到"空框 + 抖音 logo"的假阴性；
- 网络被挤占时可能一直不出来，所以要允许重载重试，而不是一次判死；
- 登录成功以 cookie 出现 sessionid 为准，不看页面文案——
  passport_csrf_token 这类 cookie 未登录时也照样存在，拿它判断会误判。
"""
from __future__ import annotations

import base64
import os
import threading
import time
import uuid
from pathlib import Path

from core.douyin import client
from core.douyin.session import (
    has_session_cookie,
    has_session_cookie_on_disk,
    open_browser,
    profile_dir,
)
from utils.logging import get_logger

log = get_logger("douyin.login")

QR_DIR = Path(os.getenv("SPARKFLOW_QR_DIR", "/app/var/douyin-qr"))
# 整个扫码会话的总时长（期间会自动换码，所以可以给得宽松些）
QR_LIFETIME_SECONDS = 600
# 等第一张二维码渲染的最长时间。实测慢网络下要几分钟，给足；
# 注意所有倒计时都从"浏览器真的打开了"起算，不按点击时刻算。
QR_RENDER_SECONDS = 180
# 单轮等码时长；到点还没出就重载重试
QR_ROUND_SECONDS = 25
# 一张码最多展示这么久就主动换新码。
# 现已不按"展示时长"换码（见 _run 里的注释）——扫码后手机上确认要时间，
# 重载会把确认流程冲掉，用户表现就是"扫了没反应"。只留作兜底上限。
QR_FRESH_SECONDS = 600
# 扫码成功后的手机确认宽限：用户要掏手机、找到推送、点确认，按 5 分钟给。
# 这段时间内绝不重载页面——实测重载会把抖音的确认流程冲掉，只能干等超时。
SCANNED_GRACE_SECONDS = 300
# 页面出现这些字样说明码已作废，立刻换码
QR_DEAD_HINTS = ("二维码已失效", "二维码已过期", "二维码失效", "请点击刷新")
# 扫码成功的信号。抖音扫码后二维码图片还挂在页面上（只是盖了层蒙版，
# src 不变），所以"码还在"不能证明没人扫。这几个字样一出，就按"已扫码、
# 等手机确认"处理：绝不换码、绝不重载。
SCAN_HINTS = ("已扫码", "扫码成功", "扫描成功", "已扫描", "请在手机上确认", "在手机上确认")

QR_SELECTORS = (
    'img[src^="data:image"]',
    '[class*="qrcode"] img',
    '[class*="qr-code"] img',
)

# 扫码之后并不一定直接登录成功：开了二次验证的账号会被拦到验证页
# （短信验证码、身份/安全验证、或"请在手机上确认"）。
# 这一步无法自动通过，但必须让用户看见、能填、且不因总超时把会话判死。
VERIFY_TEXT_HINTS = (
    "身份验证", "安全验证", "二次验证", "双重验证", "身份确认",
    "环境异常", "异常环境",
    "接收短信", "验证码已发送", "获取验证码", "请输入验证码", "输入验证码",
    "完成验证", "去验证", "立即验证", "刷脸验证",
    "请在手机上确认", "在手机上确认", "打开抖音App", "打开抖音 App", "确认登录",
    "扫描成功", "扫码成功",
)
# 验证码输入框只认"语义明确"的那几个。
# 不能用 input[type=tel]：首页手机号登录框、下载引导框都是 tel，
# 实测拿它判断会把正常页面误判成验证页（前端于是把二维码藏了）。
CODE_INPUT_SELECTORS = (
    'input[placeholder*="验证码"]',
    'input[placeholder*="校验"]',
    'input[aria-label*="验证码"]',
    'input[name*="code" i]',
    'input[id*="code" i]',
)
SUBMIT_SELECTORS = (
    'button:has-text("验证")',
    'button:has-text("下一步")',
    'button:has-text("确定")',
    'button:has-text("提交")',
    'button:has-text("登录")',
    '[type="submit"]',
)
# 验证阶段每次往后延多久：人得去收短信、翻手机，不能按秒算
VERIFY_GRACE_SECONDS = 300
# 「登录双重验证」选择页：短信不会自己发，必须点短信那个选项才触发。
# 实测 2026-12-03：同一功能不同账号文案不同——有的叫「接收短信验证码」，
# 有的叫「手机短信验证」（本机账号实测）。一律用"含短信"语义匹配，
# 排除「发送短信验证 / 获取验证码 / 重新发送」这类动作按钮。
SMS_OPTION_SELECTORS = (
    'text="接收短信验证码"',
    'text=接收短信验证码',
    'text="手机短信验证"',
    'text=手机短信验证',
    'text=短信验证码',
)
# 二次验证弹窗在 DOM 里是 <article>，登录表单的输入框在它外面。
# 实测（52pojie 同款问题）：全页找"请输入验证码"会命中登录表单里那个
# 隐藏框。所有验证相关查找都必须先锁定这个 article。
VERIFY_ARTICLE_HINTS = ("身份验证", "短信已发送至", "登录双重验证", "接收短信验证码")
# 有的版本点了「接收短信验证码」后还要再点一次「发送短信验证」才真正发短信
SEND_SMS_TEXT = "发送短信验证"# 验证阶段多久截一张现场图给前端（太快会拖慢页面）
SCREEN_INTERVAL_SECONDS = 2.0


class LoginSession:
    """一次登录尝试。

    state: starting / waiting / verify / ok / expired / failed
    verify 是扫码后的二次验证阶段——会话还活着，只是需要人在页面/手机上完成一步。
    """

    def __init__(self, account_id: str):
        self.account_id = account_id
        self.token = uuid.uuid4().hex[:12]
        self.state = "starting"
        self.detail = ""
        self.qr_path = QR_DIR / f"{self.token}.png"
        self.qr_at: float | None = None
        # 这一轮发出的二维码的 src 前缀，用来判断它还在不在页面上
        self._qr_src = ""
        self.screen_path = QR_DIR / f"screen-{self.token}.png"
        self.screen_at: float | None = None
        self.verify: dict | None = None
        self.attempts = 0
        self.started_at = time.time()
        self.finished_at: float | None = None
        # 截止时间可被验证阶段推后，所以存成属性而不是常量
        self.deadline = self.started_at + QR_LIFETIME_SECONDS
        self._pending_code: str | None = None
        self._code_tries = 0
        self._last_screen = 0.0
        self._cancelled = False
        # 二维码从页面消失但还没拿到 cookie/验证信号时，只截一张现场图，别刷屏
        self._qr_gone_dumped = False
        # 首次探测到"已扫码"的时刻；一旦置上就不再换码
        self._scanned_at: float | None = None
        self._last_text_dump = 0.0
        # 双重验证选择页点「短信验证码」的次数（只点一次，防反复触发）
        self._sms_clicks = 0
        # 前端「发送短信验证码」按钮的请求标志：由 HTTP 线程置位，
        # 浏览器线程在 verify 轮询里执行真正的代点（sync API 非线程安全）
        self._pending_sms = False
        self._thread: threading.Thread | None = None

    # -- 对外 --
    def start(self) -> None:
        QR_DIR.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(target=self._run, name=f"login-{self.account_id}", daemon=True)
        self._thread.start()

    def snapshot(self) -> dict:
        return {
            "token": self.token,
            "accountId": self.account_id,
            "state": self.state,
            "detail": self.detail,
            "qrUrl": f"/api/douyin/login/qr/{self.token}?v={int(self.qr_at or 0)}"
            if self.qr_path.exists()
            else None,
            "screenUrl": f"/api/douyin/login/screen/{self.token}?v={int(self.screen_at or 0)}"
            if self.screen_path.exists()
            else None,
            "verify": self.verify,
            "attempts": self.attempts,
            "ageSeconds": int(time.time() - self.started_at),
            "leftSeconds": max(0, int(self.deadline - time.time())),
            "expired": time.time() > self.deadline,
        }

    def submit_verify_code(self, code: str) -> bool:
        """前端把用户收到的验证码交过来，由浏览器线程代填。

        Playwright sync API 不是线程安全的，不能在请求线程里直接操作 page，
        所以只放一个待办，让登录线程在下一轮轮询里执行。
        """
        code = "".join(ch for ch in str(code or "") if ch.isalnum())
        if not code:
            return False
        self._pending_code = code
        self.detail = "已收到验证码，正在填入页面…"
        log.info("收到验证码（%d 位），等待浏览器线程代填", len(code))
        return True

    def request_sms(self) -> bool:
        """前端「发送短信验证码」按钮：请求浏览器线程代点短信选项。

        Playwright sync API 非线程安全，不能在 HTTP 请求线程里直接 page 操作，
        所以只置标志，由 _run 的 verify 轮询执行，与验证码代填同一套机制。
        """
        if self.state != "verify":
            return False
        self._pending_sms = True
        # 手动请求要突破自动代点的次数上限与冷却，用户明确要重发短信
        self._sms_clicks = 0
        self._last_sms_click = 0.0
        self.detail = "正在代点「短信验证码」，请留意手机短信…"
        log.info("前端请求重发短信验证码 token=%s", self.token)
        return True

    def _finish(self, state: str, detail: str) -> None:
        self.state = state
        self.detail = detail
        self.finished_at = time.time()
        log.info("登录会话 %s 结束：%s %s", self.token, state, detail)

    def cancel(self) -> None:
        """让会话尽快收尾（用户点了重新登录 / 想换号）。

        只把 deadline 提前不够：验证阶段每轮都会续期，会把取消顶回来，
        所以要单独的取消位。
        """
        self._cancelled = True
        self.deadline = time.time()
        self.detail = "已取消，准备重新发起"
        log.info("会话 %s 被取消，等浏览器线程收尾", self.token)

    # -- 内部 --
    def _extract_qr(self, page) -> bool:
        """把二维码取成 PNG。优先直接解码 data URL（无损、不受遮罩影响）。

        用 locator + 短超时，不用 page.evaluate 扫全页：页面 JS 忙的时候
        evaluate 会一直等到默认超时（30s），一轮 25 秒的轮询会被它拖成好几分钟。
        """
        for sel in QR_SELECTORS:
            try:
                imgs = page.locator(sel)
                total = min(imgs.count(), 12)
            except Exception:  # noqa: BLE001
                continue
            # 页面里 src 是 data: 的图片不止一张（头像、小图标都是），
            # 只取 .first 会撞上小图标然后被判尺寸不合格而漏掉真正的二维码，
            # 所以逐个看，按 naturalWidth 挑出那张大的。
            for i in range(total):
                img = imgs.nth(i)
                try:
                    src = img.get_attribute("src", timeout=1500) or ""
                    if not src.startswith("data:image"):
                        continue
                    size = img.evaluate("e => [e.naturalWidth || 0, e.naturalHeight || 0]")
                    if min(size) < 150:  # 小图标
                        continue
                    raw = src.split(",", 1)[1] if "," in src else ""
                    blob = base64.b64decode(raw)
                    self.qr_path.write_bytes(blob)
                    self.qr_at = time.time()
                    # 记下完整 src：页面里头像/图标也是 data:image，前缀匹配会撞车，
                    # 只有完整 src 精确相等才能确认"我们那张码还在页面上"
                    self._qr_src = src
                    self._qr_gone_dumped = False
                    log.info("二维码已保存 %s（%dx%d, %d bytes）", self.qr_path, size[0], size[1], len(blob))
                    return True
                except Exception as exc:  # noqa: BLE001
                    log.debug("第 %d 张图取码失败：%s", i, type(exc).__name__)
                    continue

        # 兜底：元素截图（某些情况下 img 是 canvas 绘制，没有 data URL）
        for sel in QR_SELECTORS:
            try:
                el = page.locator(sel).first
                if not el.count() or not el.is_visible():
                    continue
                box = el.bounding_box()
                if not box or box["width"] < 100:
                    continue
                el.screenshot(path=str(self.qr_path), timeout=5000)
                self.qr_at = time.time()
                self._qr_src = ""  # 截图路径拿不到 src，退回通用判据
                log.info("二维码已截图 %s（%.0fpx）", self.qr_path, box["width"])
                return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _login_dialog_open(self, page) -> bool:
        try:
            return bool(page.evaluate("() => document.body.innerText.includes('扫码登录')"))
        except Exception:  # noqa: BLE001
            return False

    def _open_login_dialog(self, page) -> None:
        """打开登录弹窗。

        实测最稳的是直接带 modal 参数进登录页；点「消息」入口作为回退
        （首页内容没加载完时点它经常不弹窗，这是最初二维码一直出不来的原因）。
        """
        if self._login_dialog_open(page):
            return
        try:
            page.goto(client.LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
        except Exception as exc:  # noqa: BLE001
            log.warning("打开登录页失败：%s", exc)

        if self._login_dialog_open(page):
            return

        for sel in ('[data-e2e="login-button"]', 'button:has-text("登录")', client.IM_ENTRY):
            try:
                el = page.locator(sel).first
                if el.count():
                    el.click(timeout=5000)
                    page.wait_for_timeout(2500)
                    log.info("已点击登录入口 %s", sel)
                    if self._login_dialog_open(page):
                        return
            except Exception as exc:  # noqa: BLE001
                log.info("点击 %s 失败：%s", sel, type(exc).__name__)

    def _dump_debug(self, page, tag: str) -> None:
        """失败时留一张现场截图。

        用 CDP 而不是 page.screenshot()：后者会等 document.fonts.ready，
        抖音的字体持续加载，实测固定 30 秒超时。
        """
        path = QR_DIR / f"debug-{tag}-{self.token}.png"
        try:
            cdp = page.context.new_cdp_session(page)
            data = cdp.send("Page.captureScreenshot", {"format": "png"})
            path.write_bytes(base64.b64decode(data["data"]))
            log.info("失败现场截图已保存 %s", path)
        except Exception as exc:  # noqa: BLE001
            log.info("现场截图失败：%s", type(exc).__name__)

    # -- 二次验证 --

    def _page_text(self, page) -> str:
        """取页面可见文字，短超时——不能让它把轮询拖住。

        两个实测坑（都踩过）：
        - locator("body").inner_text() 在抖音这种重页面上会拖到超时，静默返回空，
          验证弹窗于是永远识别不到。改用 evaluate（原生接口，不等待）。
        - 首页正文很长，截断太小会轮不到弹窗文案，给 6000。
        """
        try:
            return page.evaluate("() => (document.body && document.body.innerText) || ''")[:6000]
        except Exception:  # noqa: BLE001
            return ""

    def _has_code_input(self, page) -> bool:
        for sel in CODE_INPUT_SELECTORS:
            try:
                el = page.locator(sel).first
                if el.count() and el.is_visible():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _has_phone_input(self, page) -> bool:
        """登录弹窗的手机号登录 tab 里有个"请输入验证码"框，要能把它认出来。"""
        for sel in ('input[placeholder*="手机号"]', 'input[name="normal-input"]'):
            try:
                el = page.locator(sel).first
                if el.count() and el.is_visible():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _qr_present(self, page) -> bool:
        """我们发出的那张二维码还在不在页面上。

        按**完整 src 精确相等**认自家那张图。前缀匹配（src[:96]）实测会撞车：
        验证选择页里用户头像也是 data:image，base64 头部几乎一样，被误认成
        "码还在"导致验证页识别不出来。有精确 src 时只认精确相等；拿不到 src
        （截图路径）才退回"存在大图"的泛化判据。
        """
        want = self._qr_src
        if want:
            # Playwright 定位器能穿透 shadow DOM（querySelectorAll 不能），
            # 用精确属性匹配；data URL 不含引号，可以安全拼进选择器。
            try:
                if page.locator(f'img[src="{want}"]').count():
                    return True
            except Exception:  # noqa: BLE001
                pass
            # evaluate 兜底
            try:
                found = page.evaluate(
                    """(w) => {
                        const imgs = document.querySelectorAll('img[src^="data:image"]');
                        for (const im of imgs) { if (im.src === w) return true; }
                        return false;
                    }""",
                    want,
                )
                return bool(found)
            except Exception:  # noqa: BLE001
                pass
            return False
        try:
            imgs = page.locator('img[src^="data:image"]')
            for i in range(min(imgs.count(), 12)):
                el = imgs.nth(i)
                if not el.is_visible():
                    continue
                w, h = el.evaluate("e => [e.naturalWidth || 0, e.naturalHeight || 0]")
                if min(w, h) >= 150:
                    return True
        except Exception:  # noqa: BLE001
            return False
        return False

    def _debug_text(self, page) -> None:
        """把页面文字按 15 秒一条打进日志，用于核对扫码前后的真实文案。

        只在 SPARKFLOW_LOGIN_DEBUG=1 时开，默认不吵。
        """
        if os.getenv("SPARKFLOW_LOGIN_DEBUG", "") not in ("1", "true", "yes"):
            return
        now = time.time()
        if now - self._last_text_dump < 15:
            return
        self._last_text_dump = now
        try:
            text = self._page_text(page)
        except Exception:  # noqa: BLE001
            return
        log.info("页面文字(%d 字)：%s", len(text), text[:400].replace("\n", " | "))

    def _scan_hint(self, page) -> str | None:
        """页面上是否出现"已扫码"类字样。

        抖音扫码后二维码 img 不会消失（盖蒙版，src 不变），只看图判断不出，
        所以文字是唯一可靠信号。innerText 取不到时再退到 innerHTML 里找
        （部分文案在 canvas 容器的 aria-label / 隐藏节点里）。
        """
        try:
            text = self._page_text(page).replace(" ", "")
            for hint in SCAN_HINTS:
                if hint in text:
                    return hint
        except Exception:  # noqa: BLE001
            pass
        try:
            # 只扫文本节点，跳过 <script>/<style>：抖音的前端包里也有这些词，
            # 直接搜 innerHTML 会把静态文案当成"已扫码"。
            text = page.evaluate(
                """() => {
                    const body = document.body;
                    if (!body) return '';
                    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
                    let out = '', n, count = 0;
                    while ((n = walker.nextNode())) {
                        const p = n.parentElement;
                        if (!p) continue;
                        const tag = p.tagName;
                        if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT') continue;
                        out += n.nodeValue + '\\n';
                        if (++count > 4000 || out.length > 200000) break;
                    }
                    return out;
                }"""
            )
        except Exception:  # noqa: BLE001
            return None
        text = (text or "").replace(" ", "")
        for hint in SCAN_HINTS:
            if hint in text:
                return hint
        return None

    def _verify_article(self, page):
        """定位二次验证弹窗（<article>），找不到返回 None。"""
        try:
            articles = page.locator("article")
        except Exception:  # noqa: BLE001
            return None
        for i in range(min(articles.count(), 10)):
            art = articles.nth(i)
            try:
                if not art.is_visible():
                    continue
                text = art.inner_text(timeout=500)
            except Exception:  # noqa: BLE001
                continue
            if any(h in text for h in VERIFY_ARTICLE_HINTS):
                return art
        return None

    def _click_sms_option(self, page) -> bool:
        """在「登录双重验证」选择页点「短信验证码」，让短信真正发出。

        选择页只是菜单，不点短信那一项，手机永远收不到验证码；容器里的
        页面用户够不着，只能由我们代点。返回 True 表示这一轮确实点了。

        守卫（任一命中就不点，避免把已打开的短信页又点回选择页）：
        - 验证弹窗内部已进入输码页（弹窗里有可见验证码输入框）；
        - 点击已达上限 / 冷却期内。
        注意不能用全页 _has_code_input 判断：登录弹窗手机号 tab 常驻一个
        "请输入验证码"框，全页看永远 True，会把选择页误判成输码页、永不代点。
        实测坑：Playwright 的 text= 选择器点击"成功"但页面不动（同文案
        多节点、监听挂在外层行卡片），所以枚举真实可见节点后按坐标点。
        """
        # 已在输码页：短信已经发了，别再点，否则可能把页面点回菜单。
        # 只在验证弹窗 <article> 内部找，避开登录表单的常驻输入框。
        art = self._verify_article(page)
        if art:
            try:
                boxes = art.locator('input')
                for i in range(min(boxes.count(), 6)):
                    b = boxes.nth(i)
                    if b.is_visible():
                        typ = (b.get_attribute("type") or "").lower()
                        if typ not in ("button", "submit", "hidden"):
                            log.info("验证弹窗内已有可见输入框，判定已进入输码页，跳过代点短信选项")
                            return False
            except Exception:  # noqa: BLE001
                pass
        # 点太多次会把选择页点乱，最多 3 次（含真机慢响应的重试）
        if self._sms_clicks >= 3:
            return False
        # 冷却：防止连环快点
        if time.time() - getattr(self, "_last_sms_click", 0.0) < 6:
            return False
        try:
            info = page.evaluate(
                """() => {
                    const out = [];
                    // 文案随账号/版本而异：「接收短信验证码」「手机短信验证」「短信验证码」
                    // 都算；但排除「发送短信验证 / 获取验证码 / 重新发送」这类动作按钮，
                    // 其中「发送短信验证」在选择页第 4 项，点了会触发 douyin:// 唤端挡屏。
                    const EXCLUDE = ['发送', '获取', '重新', '已发送', '已获取'];
                    for (const e of document.querySelectorAll('body *')) {
                        const t = (e.textContent || '').trim();
                        if (!t.includes('短信')) continue;
                        if (t.length > 24) continue;
                        if (EXCLUDE.some(k => t.includes(k))) continue;
                        const r = e.getBoundingClientRect();
                        if (r.width < 5 || r.height < 5) continue;
                        const st = getComputedStyle(e);
                        if (st.visibility === 'hidden' || st.display === 'none' || +st.opacity === 0) continue;
                        // 有子元素时优先取里层纯文字节点（事件会冒泡到行卡片），
                        // 但要排除父级整行文字过长的情况（上面已按长度过滤）。
                        out.push({t, tag: e.tagName, cls: String(e.className).slice(0, 60),
                                  kids: e.childElementCount,
                                  x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2)});
                    }
                    // 去掉完全相同的坐标（父子节点同中心），保留最内层的
                    const seen = new Set();
                    return out.filter(o => {
                        const k = o.x + ':' + o.y + ':' + o.t;
                        if (seen.has(k)) return false;
                        seen.add(k); return true;
                    });
                }"""
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("枚举短信选项失败：%s", type(exc).__name__)
            return False
        if not info:
            # 留诊断：把验证弹窗里的文字打出来，方便下次定位文案差异
            art = self._verify_article(page)
            at = ""
            try:
                at = art.inner_text(timeout=500)[:200].replace("\n", " | ") if art else ""
            except Exception:  # noqa: BLE001
                pass
            log.info("页面上没找到含「短信」的可点选项节点；验证弹窗文字=%r", at)
            return False
        log.info("短信选项候选节点：%s", info)
        # 优先选叶子/里层节点（kids 最少），点击冒泡到行卡片即可触发
        cand = min(info, key=lambda o: (o.get("kids", 0), o["y"]))
        try:
            page.mouse.move(cand["x"], cand["y"])
            page.wait_for_timeout(120)
            page.mouse.click(cand["x"], cand["y"])
            self._sms_clicks += 1
            self._last_sms_click = time.time()
            log.info("已按坐标点击短信选项「%s」(%d, %d) 第 %d 次",
                     cand.get("t", "?"), cand["x"], cand["y"], self._sms_clicks)
        except Exception as exc:  # noqa: BLE001
            log.warning("点击短信选项失败：%s", exc)
            return False
        # 有的版本选完方式还要点一次「发送短信验证」才真正发短信。
        # 但只在已进入"输码页"时才补点：选择菜单的第 4 个选项也叫
        # 「发送短信验证」（实测 2026-12-03），菜单还在时点它会触发
        # douyin:// 唤端链接，弹出 Chromium 系统对话框把整个页面挡死。
        page.wait_for_timeout(900)
        if self._has_code_input(page):
            art = self._verify_article(page)
            if art:
                try:
                    send = art.get_by_text(SEND_SMS_TEXT, exact=True)
                    if send.count() and send.first.is_visible():
                        send.first.click()
                        log.info("已补点「%s」", SEND_SMS_TEXT)
                except Exception as exc:  # noqa: BLE001
                    log.debug("补点发送按钮失败：%s", type(exc).__name__)
        return True

    def _detect_verify(self, page) -> dict | None:
        """页面是否停在二次验证步骤；返回给前端的描述。

        实测坑：登录弹窗（手机号登录 tab）本身就带「请输入验证码」，和真正的
        验证页长得一样，只看输入框必然误判。所以判定顺序是：
          1) 出现「已扫码 / 请在手机上确认」→ 直接进验证阶段（手机确认型）；
          2) 出现强验证字样（身份验证 / 验证码已发送 / 接收短信…）→ 验证页；
          3) 还挂着二维码、或同时有手机号框 + 验证码框 → 这是登录表单，继续等扫码。
        这里只"看见"验证步骤，不做任何绕过——验证必须由账号主人完成。
        """
        text = self._page_text(page).replace(" ", "")
        has_code = self._has_code_input(page)
        has_phone = self._has_phone_input(page)
        qr_present = self._qr_present(page)
        hit = next((h for h in VERIFY_TEXT_HINTS if h.replace(" ", "") in text), None)

        phone_hits = ("扫描成功", "扫码成功", "请在手机上确认", "在手机上确认",
                      "打开抖音App", "确认登录")
        strong_hits = ("身份验证", "安全验证", "二次验证", "双重验证", "身份确认",
                       "环境异常", "异常环境", "刷脸验证",
                       "验证码已发送", "接收短信")
        # 注意：「获取验证码」「请输入验证码」是登录弹窗手机号 tab 的常驻文案
        # （实测 2026-12-03：码还在页面上就被这几个词误判成验证页），绝不能
        # 当成验证页信号。真正的短信验证页会带「接收短信/验证码已发送」。

        # 1) 已扫码 / 手机确认中：二维码可能还盖着蒙版挂在页面上（src 不变），
        #    文案优先级最高。
        if any(h in text for h in phone_hits):
            kind = "phone"
            hit = next(h for h in phone_hits if h in text)
        # 2) 我们发出的二维码还挂在页面上 → 一定是"等扫码"。登录弹窗的
        #    手机号 tab 自带「获取验证码」字样（实测 2026-12-03 误判现场），
        #    它出现在等码阶段属于正常，绝不能当成验证页。
        elif qr_present:
            return None
        # 3) 码已离屏 + 强验证字样 → 真正的验证页
        elif (hit := next((h for h in strong_hits if h in text), None)):
            kind = "code" if (has_code or "验证码" in hit) else "other"
        elif has_code and not has_phone:
            kind = "code"
        else:
            # 二维码没了但也没有验证信号：可能只是弹窗关闭/页面跳转，继续等
            return None

        if kind == "code" and has_code:
            hint = "账号开启了二次验证，请输入手机收到的验证码"
        elif kind == "code":
            hint = "页面要求输入验证码，但没定位到输入框，请对照下方画面操作"
        elif kind == "phone":
            hint = "已扫码，请在手机抖音上确认登录"
        elif "双重验证" in text or "身份确认" in text:
            # 抖音的「登录双重验证」选择页（短信/刷脸/密码），还没进到输码步骤。
            # 短信不会自己发，由登录线程代点「接收短信验证码」。
            hint = "已触发登录双重验证，正在自动选择「接收短信验证码」，请留意手机短信"
        else:
            hint = f"页面要求额外验证（{hit}），请看下方画面按提示操作"
        return {
            "kind": kind,
            "needCode": has_code,
            "hasPhoneInput": has_phone,
            "qrPresent": qr_present,
            "hint": hint,
            "matched": hit,
        }

    def _capture_screen(self, page) -> None:
        """把验证页的实时画面推给前端（JPEG 省带宽，2 秒一张）。"""
        now = time.time()
        if now - self._last_screen < SCREEN_INTERVAL_SECONDS:
            return
        self._last_screen = now
        try:
            cdp = page.context.new_cdp_session(page)
            data = cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": 72})
            self.screen_path.write_bytes(base64.b64decode(data["data"]))
            self.screen_at = time.time()
            try:
                cdp.detach()
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            log.debug("验证页截图失败：%s", type(exc).__name__)

    def _apply_pending_code(self, page) -> None:
        """把前端交来的验证码填进页面并提交。

        首选：在验证弹窗（<article>）内部按语义找输入框和「验证」按钮——
        登录表单的同名输入框都在弹窗外面，全页搜必踩坑（52pojie 实测同款）。
        兜底：枚举全页可见输入框按坐标点进去键盘输入。
        """
        code = self._pending_code
        if not code:
            return
        self._pending_code = None

        art = self._verify_article(page)
        if art:
            try:
                otp = art.get_by_role("textbox", name="请输入验证码").last
                if otp.count() and otp.is_visible():
                    otp.click(timeout=3000)
                    otp.fill("")
                    otp.type(code, delay=60)
                    page.wait_for_timeout(400)
                    submitted = False
                    try:
                        btn = art.get_by_text("验证", exact=True).last
                        if btn.count() and btn.is_visible():
                            btn.click(timeout=3000)
                            submitted = True
                    except Exception:  # noqa: BLE001
                        pass
                    if not submitted:
                        otp.press("Enter")
                    self.detail = "验证码已提交，等待验证结果…"
                    log.info("验证码已在弹窗内提交（%d 位，点按钮=%s）", len(code), submitted)
                    page.wait_for_timeout(1500)
                    self._code_tries = 0
                    return
            except Exception as exc:  # noqa: BLE001
                log.warning("弹窗内代填失败，转坐标兜底：%s", type(exc).__name__)
        self._fill_code_by_coords(page, code)

    def _fill_code_by_coords(self, page, code: str) -> None:
        """坐标兜底：枚举全页可见输入框，挑语义最匹配的键入并提交。"""
        try:
            cands = page.evaluate(
                """() => {
                    const out = [];
                    for (const e of document.querySelectorAll('input')) {
                        const r = e.getBoundingClientRect();
                        if (r.width < 20 || r.height < 10) continue;
                        const st = getComputedStyle(e);
                        if (st.visibility === 'hidden' || st.display === 'none') continue;
                        if (['button','submit','checkbox','radio','file','hidden'].includes(e.type)) continue;
                        out.push({
                            ph: (e.placeholder || e.getAttribute('aria-label') || '').slice(0, 40),
                            name: (e.name || e.id || '').slice(0, 40),
                            type: e.type,
                            x: Math.round(r.x + r.width / 2),
                            y: Math.round(r.y + r.height / 2),
                        });
                    }
                    return out;
                }"""
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("枚举输入框失败：%s", type(exc).__name__)
            self._code_tries += 1
            if self._code_tries <= 5:
                self._pending_code = code
            return
        log.info("可见输入框 %d 个：%s", len(cands or []), cands)
        if not cands:
            self._code_tries += 1
            if self._code_tries <= 5:
                self._pending_code = code
            else:
                self.detail = "页面上找不到验证码输入框，请对照下方画面手动输入"
                log.warning("连续 %d 次找不到验证码输入框，放弃代填", self._code_tries)
            return

        def score(c):
            s = 0.0
            t = (c.get("ph") or "") + (c.get("name") or "")
            if "验证码" in t or "校验" in t:
                s -= 1000
            elif "code" in t.lower():
                s -= 500
            if c.get("type") in ("tel", "number"):
                s -= 50
            # 同分时选靠屏幕上方的（验证弹窗在页面中上位置）
            return s + max(0.0, c["y"]) / 10000.0

        cands.sort(key=score)
        cand = cands[0]
        log.info("选中输入框：%s", cand)
        try:
            page.mouse.click(cand["x"], cand["y"])
            page.wait_for_timeout(300)
            # 三连 Ctrl+A 清掉已有内容，再逐字敲（fill 不触发页面校验回调）
            page.keyboard.press("Control+a")
            page.keyboard.press("Delete")
            page.keyboard.type(code, delay=60)
            page.wait_for_timeout(400)
        except Exception as exc:  # noqa: BLE001
            log.warning("键入验证码失败：%s", exc)
            self._code_tries += 1
            if self._code_tries <= 5:
                self._pending_code = code
            return

        # 找可见的「验证/确定」按钮按坐标点；找不到就回车
        try:
            btns = page.evaluate(
                """() => {
                    const out = [];
                    for (const e of document.querySelectorAll('button, [role="button"], a')) {
                        const r = e.getBoundingClientRect();
                        if (r.width < 20 || r.height < 10) continue;
                        const st = getComputedStyle(e);
                        if (st.visibility === 'hidden' || st.display === 'none') continue;
                        const t = (e.textContent || '').trim();
                        if (!t || t.length > 8) continue;
                        if (!/验证|确定|提交|下一步|登录/.test(t)) continue;
                        out.push({t, x: Math.round(r.x + r.width / 2),
                                  y: Math.round(r.y + r.height / 2)});
                    }
                    return out;
                }"""
            )
        except Exception:  # noqa: BLE001
            btns = []
        clicked = False
        if btns:
            # 排除"获取验证码/重新发送"这种会重发短信的按钮
            btns = [b for b in btns if "获取" not in b["t"] and "发送" not in b["t"]]
            if btns:
                # 验证弹窗在 DOM 尾部：精确叫「验证」的优先，同分取最后一个，
                # 避开背景登录页那个「登录」按钮（实测会点错）
                exact = [b for b in btns if b["t"] == "验证"]
                pick = (exact or btns)[-1]
                try:
                    page.mouse.click(pick["x"], pick["y"])
                    clicked = True
                    log.info("点击提交按钮：%s", pick["t"])
                except Exception as exc:  # noqa: BLE001
                    log.warning("点提交按钮失败：%s", exc)
        if not clicked:
            try:
                page.keyboard.press("Enter")
            except Exception:  # noqa: BLE001
                pass
        self.detail = "验证码已提交，等待验证结果…"
        log.info("验证码已提交（%d 位，点按钮=%s）", len(code), clicked)
        page.wait_for_timeout(1500)

    def _wait_qr(self, page, deadline: float) -> bool:
        """在 deadline 前把二维码抓下来；一轮 25 秒，到点重载换入口重试。"""
        while time.time() < deadline:
            round_end = min(deadline, time.time() + QR_ROUND_SECONDS)
            while time.time() < round_end:
                page.wait_for_timeout(1500)
                if self._extract_qr(page):
                    return True
            if time.time() >= deadline:
                break
            self.attempts += 1
            log.info("第 %d 轮未取到二维码，重载重试", self.attempts)
            try:
                page.goto(client.LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2000)
                self._open_login_dialog(page)
            except Exception as exc:  # noqa: BLE001
                log.warning("重载登录页失败：%s", exc)
        return False

    def _qr_dead(self, page) -> bool:
        """页面是否已把当前二维码判死（"二维码已失效"）。"""
        try:
            text = page.locator("body").inner_text(timeout=2000)[:600]
        except Exception:  # noqa: BLE001
            return False
        return any(hint in text.replace(" ", "") for hint in QR_DEAD_HINTS)

    def _refresh_qr(self, page) -> bool:
        """换一张新码：重载登录页 → 重新弹登录框 → 等新码。

        why 不点页面上的"刷新"：那个按钮的类名不稳定，重载更可靠，
        代价只是多等几秒。
        """
        log.info("换码：重载登录页（旧码已展示 %s 秒）",
                 int(time.time() - (self.qr_at or self.started_at)))
        try:
            page.goto(client.LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            log.warning("换码重载失败：%s", exc)
            return False
        page.wait_for_timeout(2000)
        self._open_login_dialog(page)
        # 旧图先删掉，避免前端拿到上一张；新图写回同一个路径，靠 qr_at 做版本号
        try:
            self.qr_path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        self.qr_at = None
        return self._wait_qr(page, time.time() + QR_ROUND_SECONDS + 15)

    def _run(self) -> None:
        try:
            # 登录页必须保留图片：二维码就是图片，拦了就扫不到码
            with open_browser(self.account_id, headless=False) as ctx:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                # 登录弹层背后也有自动播放的视频流，一并掐掉（不影响二维码图片）
                client.block_media(page)

                if has_session_cookie(ctx):
                    self._finish("ok", f"已有登录态，无需扫码（{profile_dir(self.account_id)}）")
                    return

                # 直接进登录页（带 modal 参数会弹登录框），不走"先开首页再点消息入口"：
                # 首页内容未加载完时点击经常不弹窗，二维码就一直出不来。
                try:
                    page.goto(client.LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(2500)
                except Exception as exc:  # noqa: BLE001
                    log.warning("打开登录页失败：%s", exc)

                self._open_login_dialog(page)
                self.state = "waiting"
                self.detail = "正在获取二维码"

                # 实测坑：慢网络下二维码几分钟才渲染出来。所有倒计时都从
                # "浏览器真的打开了"起算——按点击时刻算的话，码刚就绪会话就
                # 过期，用户扫到的是控制台上挂着的一张死码，什么都不会发生。
                anchor = time.time()
                self.deadline = anchor + QR_LIFETIME_SECONDS

                # 等码：给足时间，网络慢时靠重载兜底
                if not self._wait_qr(page, anchor + QR_RENDER_SECONDS):
                    self._dump_debug(page, "noqr")
                    self._finish("failed", f"{QR_RENDER_SECONDS} 秒内没拿到二维码，请检查网络或稍后重试")
                    return

                # 码就绪 ≠ 会话还剩很多时间，重新计时，别让用户扫到刚生成的死码
                self.deadline = max(self.deadline, time.time() + QR_LIFETIME_SECONDS)
                self.detail = "请用抖音 App 扫码登录"
                log.info("二维码就绪，等待扫码 token=%s", self.token)

                # 等扫码：cookie 出现即成功；码旧了或页面判死就自动换新码。
                # 扫完若被拦到二次验证页，转 verify 状态——不结束会话、倒计时往后延。
                while time.time() < self.deadline and not self._cancelled:
                    if has_session_cookie(ctx):
                        # 让 cookie / localStorage 落盘，否则关掉浏览器就丢了
                        page.wait_for_timeout(2500)
                        self._finish("ok", f"登录成功（profile: {profile_dir(self.account_id)}）")
                        return

                    verify = self._detect_verify(page)
                    if verify is not None:
                        if self.state != "verify" or self.verify != verify:
                            log.info("进入二次验证 %s", verify)
                        self.verify = verify
                        self.state = "verify"
                        self.detail = verify["hint"]
                        # 人在收短信、找手机，不能按秒卡；每轮都续上宽限时间
                        if not self._cancelled:
                            self.deadline = max(self.deadline, time.time() + VERIFY_GRACE_SECONDS)
                        # 选择页只是菜单：代点「短信验证码」才会真的发短信。
                        # 不要再依赖 verify["matched"] == "双重验证" 这种字符串判断——
                        # 实测页面里「二次验证 / 身份验证 / 双重验证」常同时出现，
                        # matched 取的是命中列表里第一个，根本轮不到「双重验证」，
                        # 结果卡在选择页永远不点（用户现场 2026-12-04）。
                        # 改为每轮都尝试，由 _click_sms_option 内部守卫决定：
                        # 已在输码页 / 点够次数 / 冷却中 / 页面无短信选项，都会自动跳过。
                        if self._pending_sms:
                            # 用户点了「发送短信验证码」按钮：强制代点一次
                            self._pending_sms = False
                            if self._click_sms_option(page):
                                self.detail = "已代点「短信验证码」，请查收短信并填入验证码"
                                self._capture_screen(page)
                                page.wait_for_timeout(1200)
                                continue
                            self.detail = "暂时没找到短信选项，请看下方画面；也可再点一次「发送短信验证码」"
                        elif self._click_sms_option(page):
                            self.detail = "已自动选择「短信验证码」，请查收短信并填入验证码"
                            self._capture_screen(page)
                            page.wait_for_timeout(1500)
                            continue
                        if self._pending_code:
                            self._apply_pending_code(page)
                        self._capture_screen(page)
                        page.wait_for_timeout(1200)
                        continue

                    if self.state == "verify":
                        # 验证页过去了：要么成功（下一轮判 cookie），要么退回登录框
                        log.info("已离开验证页，回到等扫码状态")
                        self.state = "waiting"
                        self.verify = None
                        self._pending_code = None
                        self._code_tries = 0
                        self.detail = "请用抖音 App 扫码登录"

                    self._debug_text(page)
                    # 码还在页面上不代表没人扫（抖音只盖蒙版不改 src），
                    # 所以先看文字信号：出现「已扫码 / 扫码成功」就锁死不再换码。
                    hint = self._scan_hint(page)
                    if hint:
                        if not self._scanned_at:
                            self._scanned_at = time.time()
                            self._dump_debug(page, "scanned")
                            log.info("检测到扫码信号（%s），停止换码，等手机确认", hint)
                        self.state = "waiting"
                        self.detail = "已扫码，请在手机抖音上点「确认登录」"
                        self.deadline = max(self.deadline, time.time() + SCANNED_GRACE_SECONDS)
                        self._capture_screen(page)
                        page.wait_for_timeout(1500)
                        continue
                    # 手机上点了「取消」会退回登录框：解除锁定，允许重新扫码
                    if self._scanned_at and self._qr_dead(page):
                        log.info("手机端取消了确认，二维码需重发")
                        self._scanned_at = None
                        self.detail = "手机上已取消，正在换新码"
                        self._refresh_qr(page)
                        page.wait_for_timeout(1500)
                        continue

                    # 码从页面上消失了，但既没 cookie 也没文字信号：
                    # 可能只是页面重绘/弹窗收起，给一次宽限但不当成确定已扫。
                    qr_now = self._qr_present(page)
                    if self.qr_at and not qr_now and not self._qr_gone_dumped:
                        self._qr_gone_dumped = True
                        self._dump_debug(page, "qrgone")
                        log.info("二维码已从页面消失（cookie 未出现、未见文字信号），已留现场图")
                        self.detail = "二维码已离屏，正在确认登录状态…"
                        self.deadline = max(self.deadline, time.time() + SCANNED_GRACE_SECONDS)

                    if self._qr_gone_dumped:
                        if qr_now:
                            log.info("二维码回到页面，继续等待扫码")
                            self._qr_gone_dumped = False
                        else:
                            # 抖音可能悄悄换掉了 img 的 src（自动刷新码）：
                            # 持续重取，一旦页面上出现新码就同步过来，别困在旧 src 上。
                            if self._extract_qr(page):
                                log.info("检测到抖音更换了二维码，已同步新码")
                                self._qr_gone_dumped = False
                            else:
                                self._capture_screen(page)
                                page.wait_for_timeout(2000)
                                continue

                    # 只在页面自己说码失效时才换码。
                    # 曾经按"展示满 90 秒就换"：用户扫码后在手机上确认的那几十秒里
                    # 页面被重载，确认落到作废的码上，表现就是"扫了没后续"。
                    if self._qr_dead(page):
                        self.detail = "二维码已过期，正在换新码"
                        if not self._refresh_qr(page):
                            log.warning("换码失败，沿用旧码继续等")
                        else:
                            self.detail = "请用抖音 App 扫码登录"
                            log.info("新码就绪 token=%s", self.token)
                    page.wait_for_timeout(2000)

                suffix = "；二次验证未完成" if self.state == "verify" else ""
                self._finish("expired", f"扫码/验证超时，请重新发起登录{suffix}")
        except Exception as exc:  # noqa: BLE001
            self._finish("failed", f"{type(exc).__name__}: {exc}")
            log.exception("登录流程异常")


_SESSIONS: dict[str, LoginSession] = {}
_LOCK = threading.Lock()


def start_login(account_id: str, *, force: bool = False) -> LoginSession:
    with _LOCK:
        old = _SESSIONS.get(account_id)
        if old and _active(old) and not force:
            return old
        if old and _active(old) and force:
            # 用户不想等这轮了：让旧会话尽快收尾，别把账号锁占满 3 分钟
            old.cancel()
        sess = LoginSession(account_id)
        _SESSIONS[account_id] = sess
    sess.start()
    return sess


# 这些状态算"会话还在跑"，别重复起浏览器
LIVE_STATES = ("starting", "waiting", "verify")


def _active(sess: LoginSession) -> bool:
    return sess.state in LIVE_STATES and not sess.snapshot()["expired"]


def get_session(token: str) -> LoginSession | None:
    for sess in _SESSIONS.values():
        if sess.token == token:
            return sess
    return None


def latest_for(account_id: str) -> LoginSession | None:
    return _SESSIONS.get(account_id)


def busy(account_id: str) -> bool:
    """该账号是否有正在进行的登录（扫码/验证时不要再去抢浏览器）。"""
    sess = _SESSIONS.get(account_id)
    return bool(sess and _active(sess))


def logged_in(account_id: str) -> bool | None:
    """只读判断 profile 是否还能用。

    返回 None 表示"查不了"（浏览器正被扫码占用），前端据此显示"检查中"
    而不是错误地报未登录。

    先读 profile 里的 Cookies 数据库：命中登录 cookie 就直接返回，
    整个过程不启动浏览器（4G 主机上起一个 Chromium 就是几百 MB）。
    只有读不到时才回退到起浏览器确认——比如刚扫完码 cookie 还没落盘。
    """
    on_disk = has_session_cookie_on_disk(account_id)
    if on_disk is True:
        return True

    # 扫码进行中就别再抢浏览器了
    if busy(account_id):
        return None

    try:
        with open_browser(account_id, headless=False, wait=0) as ctx:
            return has_session_cookie(ctx)
    except RuntimeError:
        log.info("账号 %s 浏览器正忙，跳过登录态检查", account_id)
        return None
    except Exception:  # noqa: BLE001
        log.warning("登录态检查失败", exc_info=True)
        return False
