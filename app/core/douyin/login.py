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
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

from core.douyin import client, verify_probe
from core.douyin.session import (
    has_session_cookie,
    has_session_cookie_on_disk,
    kill_browser,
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
SCAN_HINTS = ("已扫码", "扫码成功", "扫描成功", "已扫描", "请在手机上确认",
              "在手机上确认", "需在手机上进行确认", "手机上进行确认")

# 登录弹层各级入口的最长轮询观察时间（秒）。弹层不是"点了立刻出"，必须轮询等：
# 2026-12-07 有头实测 user/self 自动弹层 4.9~6.2s、旧 deep-link 重定向到
# /jingxuan 后弹层 20s+、点右上角登录按钮后 3~5s；慢机（fnOS 容器）导航本身
# 就要 15~22 秒。2026-12-16 容器探针三段对照实测 /chat 未登录自动弹层 7.0s
# + 二维码 2.0s（同轮 user/self 9.0s、deep-link 6.0s），/chat 升为首选。
# 旧版每级固定等 2.5 秒查一次就判死、立刻换级，NAS 上三级
# 全误判（日志 20:26:45~20:27:03 全是"没弹层"），码始终出不来。
DIALOG_AUTO_WAIT_S = 20       # 首选 /chat（user/self 兜底同用），等自动弹层
DIALOG_DEEPLINK_WAIT_S = 35   # 旧 deep-link（含重定向 + 弹层渲染）
DIALOG_CLICK_WAIT_S = 12      # 点登录按钮后等弹层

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
VERIFY_ARTICLE_HINTS = (
    "身份验证", "安全验证", "二次验证", "双重验证", "身份确认", "完成验证",
    "短信已发送至", "接收短信验证码", "获取短信验证码",
)
# 登录弹窗（同一个 modal 里的另一套 UI）的专属文案。用它把登录表单
# 从"验证弹窗"里排除掉：两边都有"验证"字样和验证码输入框。
LOGIN_DIALOG_MARKERS = ("扫码登录", "验证码登录", "密码登录", "用户协议", "登录后免费")
# 只在验证 UI 里出现、登录扫码页没有的文案。用来判断"验证层是不是真的在最上面"：
# 这些字被别的层盖住时，elementFromPoint 命中不到它。
VERIFY_LANDMARKS = (
    "登录双重验证", "接收短信验证码", "手机短信验证", "短信验证码",
    "身份验证", "安全验证", "短信已发送至", "获取短信验证码", "验证码已发送",
)
# 有的版本点了「接收短信验证码」后还要再点一次「发送短信验证」才真正发短信
SEND_SMS_TEXT = "发送短信验证"# 验证阶段多久截一张现场图给前端（太快会拖慢页面）
SCREEN_INTERVAL_SECONDS = 2.0


class LoginSession:
    """一次登录尝试。

    state: starting / waiting / verify / ok / expired / failed
    verify 是扫码后的二次验证阶段——会话还活着，只是需要人在页面/手机上完成一步。
    """

    def __init__(self, account_id: str, *, relogin: bool = False):
        self.account_id = account_id
        # 强制重新登录（2026-12-23 降级事故）：profile 已有登录 cookie 也
        # 清掉重扫。降级态 cookie 还在但服务端不认，不清的话 _run 开头就
        # 短路「已有登录态，无需扫码」，恢复入口被自己的登录态检查堵死。
        self._relogin = relogin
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
        # 浏览器是否正被本会话持有（在 _run 里进入 open_browser 后置上，
        # _finish 清掉）：cancel 据此决定要不要直接杀浏览器进程
        self._browser_up = False
        # 双重验证选择页点「短信验证码」的次数（只点一次，防反复触发）
        self._sms_clicks = 0
        # 短信确认已发出的时刻：置上后 60 秒内不再点"获取验证码"，避免频控
        self._sms_sent_at: float | None = None
        # 前端「发送短信验证码」按钮的请求标志：由 HTTP 线程置位，
        # 浏览器线程在 verify 轮询里执行真正的代点（sync API 非线程安全）
        self._pending_sms = False
        # 验证页快照只存一次（进验证态那一刻），供排查真实 DOM 结构用
        self._verify_dumped = False
        self._verify_dumped_after = False
        # 记录当前盯着的页面，页面被关掉/换新标签时用来迁移
        self._page_id: int | None = None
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
        self._sms_sent_at = None
        self.detail = "正在代点「短信验证码」，请留意手机短信…"
        log.info("前端请求重发短信验证码 token=%s", self.token)
        return True

    def _finish(self, state: str, detail: str) -> None:
        self.state = state
        self.detail = detail
        self.finished_at = time.time()
        self._browser_up = False
        log.info("登录会话 %s 结束：%s %s", self.token, state, detail)

    def cancel(self) -> None:
        """让会话尽快收尾（用户点了重新登录 / 想换号）。

        只把 deadline 提前不够：验证阶段每轮都会续期，会把取消顶回来，
        所以要单独的取消位。

        浏览器也必须直接结束：cancel 从 Web 请求线程调用，Playwright
        sync 对象归旧浏览器线程所有，跨线程 close 违规；旧线程要等当前
        goto / wait_for_timeout（goto 最长 45 秒）返回才释放浏览器槽位，
        新会话就卡在"槽位被占用"上干等（2026-12-07 用户现场）。杀掉
        浏览器进程后旧线程立刻抛 TargetClosed、沿 finally 释放槽位。
        """
        self._cancelled = True
        self.deadline = time.time()
        self.detail = "已取消，准备重新发起"
        log.info("会话 %s 被取消", self.token)
        if self._browser_up:
            n = kill_browser(self.account_id)
            if n:
                log.info("已直接结束 %d 个旧浏览器进程（账号 %s），槽位马上释放",
                         n, self.account_id)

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

    def _wait_dialog(self, page, seconds: int) -> bool:
        """轮询等登录弹层出现，每秒查一次，出现即返回。

        不能"等固定 2.5 秒查一次"：弹层渲染 4.9~20 秒不等（见常量注释），
        单次采样必然在慢机上误判成"没弹层"。
        """
        for _ in range(max(1, seconds)):
            if self._cancelled:
                return False
            if self._login_dialog_open(page):
                return True
            page.wait_for_timeout(1000)
        return self._login_dialog_open(page)

    def _open_login_dialog(self, page) -> None:
        """打开登录弹窗（每级入口轮询等够，见 _wait_dialog）。

        首选 /chat（2026-12-16 容器探针实测：未登录自动弹层 7.0s + 二维码
        2.0s，同轮快于 user/self 的 9.0s，且扫码落地即会话列表）；没弹依次
        回退 user/self（老首选，同样自动弹层）、旧 deep-link `/?modal_id=login`；
        再不行点右上角登录按钮（首页内容没加载完时点击经常不弹窗，这是最初
        二维码一直出不来的原因）。
        """
        if self._login_dialog_open(page):
            return
        # 已经在首选入口上就别重复 goto：调用方（_wait_qr/_refresh_qr）刚
        # 导航过，再 goto 一次在慢机上白扔 15~22 秒，还会重置页面加载进度。
        if "/chat" not in (page.url or ""):
            log.info("登录弹层未开，首选入口 %s", client.CHAT_URL)
            try:
                page.goto(client.CHAT_URL, wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:  # noqa: BLE001
                log.warning("打开登录页失败：%s", exc)
        if self._wait_dialog(page, DIALOG_AUTO_WAIT_S):
            log.info("登录弹层已开（首选入口 /chat），当前 URL %s", page.url)
            return

        # 兜底 1：user/self（老首选，未登录是登录墙，同样自动弹层）
        log.info("首选入口 /chat %d 秒没弹层（URL %s），回退 user/self",
                 DIALOG_AUTO_WAIT_S, page.url)
        try:
            page.goto(client.LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            log.warning("打开 user/self 失败：%s", exc)
        if self._wait_dialog(page, DIALOG_AUTO_WAIT_S):
            log.info("登录弹层已开（user/self 兜底），当前 URL %s", page.url)
            return

        # 兜底 2：旧 deep-link（带 modal 参数直接弹框）
        log.info("user/self %d 秒也没弹层（URL %s），回退旧 deep-link",
                 DIALOG_AUTO_WAIT_S, page.url)
        try:
            page.goto(client.LOGIN_URL_FALLBACK, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            log.warning("打开旧登录入口失败：%s", exc)
        if self._wait_dialog(page, DIALOG_DEEPLINK_WAIT_S):
            log.info("登录弹层已开（旧 deep-link 兜底），当前 URL %s", page.url)
            return

        # 兜底 3：点右上角「登录」按钮（user/self 上实测在 (1176, 9)）
        log.info("旧 deep-link %d 秒也没弹层（URL %s），改点登录按钮",
                 DIALOG_DEEPLINK_WAIT_S, page.url)
        for sel in ('[data-e2e="login-button"]', 'button:has-text("登录")', client.IM_ENTRY):
            try:
                el = page.locator(sel).first
                if el.count():
                    el.click(timeout=5000)
                    log.info("已点击登录入口 %s，轮询等弹层", sel)
                    if self._wait_dialog(page, DIALOG_CLICK_WAIT_S):
                        log.info("登录弹层已开（点按钮兜底），当前 URL %s", page.url)
                        return
            except Exception as exc:  # noqa: BLE001
                log.info("点击 %s 失败：%s", sel, type(exc).__name__)
            if self._cancelled:
                return
        log.warning("四级入口都没开出登录弹层（最终 URL %s）", page.url)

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

    def _dump_verify(self, page, tag: str) -> None:
        """进入验证态时存一份现场快照（真实 DOM / URL / iframe / 截图）。

        验证页的文案在账号与灰度版本之间差异极大，之前几轮都栽在"猜文案"上。
        存下来一次，后续按真实结构写选择器，不用再让用户反复扫码试。
        """
        try:
            path = verify_probe.save(page, QR_DIR, tag, self.token)
            if path is not None:
                log.info("验证页快照：%s", path)
                try:
                    data = json.loads(Path(path).read_text(encoding="utf-8"))
                    for line in verify_probe.summarize(data).splitlines()[:24]:
                        log.info("  %s", line)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            log.warning("验证页快照失败", exc_info=True)

        # 验证 UI 在 shadow root 里，普通 DOM dump 抓不到它的完整结构，
        # 单独把组件的 outerHTML 存一份——改选择器时照这个来。
        try:
            comp = self._verify_component(page)
            if comp is not None:
                html = comp.evaluate("e => e.outerHTML") or ""
                (QR_DIR / f"verify-{tag}-{self.token}-component.html").write_text(
                    html, encoding="utf-8"
                )
                log.info("验证组件文字：%r", self._component_text(comp)[:300])
        except Exception:  # noqa: BLE001
            log.debug("验证组件 HTML 导出失败", exc_info=True)

    def _page_rank(self, p) -> tuple[int, int]:
        """给候选页面打分：越像"验证页"分越高；同分时新开的标签优先。

        为什么要看多页：抖音有些账号的二次验证会另开标签页到安全校验域，
        我们只盯 ctx.pages[0] 的话，看到的是那个还挂着二维码的旧页面，
        于是永远判不出"已进入验证"，用户端表现就是卡住不动。
        """
        try:
            if p.is_closed():
                return (-99, 0)
            url = p.url or ""
        except Exception:  # noqa: BLE001
            return (-99, 0)
        score = 0
        if any(k in url for k in ("verify", "security", "sso", "passport", "captcha", "safe")):
            score += 5
        try:
            text = p.evaluate("() => (document.body && document.body.innerText || '').slice(0, 3000)")
        except Exception:  # noqa: BLE001
            text = ""
        if any(h in text for h in ("双重验证", "二次验证", "身份验证", "安全验证",
                                   "接收短信", "验证码已发送", "完成验证")):
            score += 3
        if any(h in text for h in SCAN_HINTS):
            score += 1
        return (score, 1 if text else 0)

    def _current_page(self, ctx, fallback):
        """每轮取一次"该盯哪个页面"，兼容验证页新开标签。"""
        try:
            pages = [p for p in ctx.pages if not p.is_closed()]
        except Exception:  # noqa: BLE001
            return fallback
        if not pages:
            return fallback
        ranked = sorted(pages, key=lambda p: self._page_rank(p))
        best = ranked[-1]
        if best is not fallback:
            try:
                log.info("切换观察页面 → %s（共 %d 个标签）", (best.url or "")[:120], len(pages))
                for p in pages:
                    log.info("  标签 %s score=%s", (p.url or "")[:120], self._page_rank(p))
            except Exception:  # noqa: BLE001
                pass
            return best
        return fallback

    def _page_text(self, page) -> str:
        """取页面可见文字，短超时——不能让它把轮询拖住。

        两个实测坑（都踩过）：
        - locator("body").inner_text() 在抖音这种重页面上会拖到超时，静默返回空，
          验证弹窗于是永远识别不到。改用 evaluate（原生接口，不等待）。
        - 首页正文很长，截断太小会轮不到弹窗文案，给 6000。

        注意：**innerText 跨不进 shadow DOM**。抖音的登录/验证组件是自定义元素，
        弹窗文字全在 shadow root 里，光看 innerText 永远是一页空白登录框——
        这也是之前"二次验证识别不出来"的根因之一。需要 shadow 文本时用
        _shadow_text() 拼上。
        """
        try:
            return page.evaluate("() => (document.body && document.body.innerText) || ''")[:6000]
        except Exception:  # noqa: BLE001
            return ""

    def _shadow_text(self, page) -> str:
        """收集所有 shadow root 里的文字（穿透自定义元素）。"""
        try:
            return page.evaluate(
                """() => {
                    const parts = [];
                    const seen = new Set();
                    const walk = (root, depth) => {
                        if (!root || depth > 40) return;
                        let els;
                        try { els = root.querySelectorAll('*'); } catch (e) { return; }
                        for (const e of els) {
                            if (!e.shadowRoot || seen.has(e.shadowRoot)) continue;
                            seen.add(e.shadowRoot);
                            parts.push(e.shadowRoot.textContent || '');
                            walk(e.shadowRoot, depth + 1);
                        }
                    };
                    walk(document.body, 0);
                    return parts.join('\\n');
                }"""
            )[:8000]
        except Exception:  # noqa: BLE001
            return ""

    def _verify_component(self, page):
        """定位抖音的验证组件容器（class 前缀 uc_verification_component）。

        这是真实的验证 UI：它挂在自定义元素的 shadow root 里，不是 <article>。
        类名带构建哈希（uc_verification_component_typography-IDQpSA），
        所以只能按前缀匹配。Playwright 的 CSS 选择器能穿透 shadow DOM。
        """
        for sel in ('[class*="uc_verification_component"]',
                    '[class*="verification_component"]'):
            try:
                loc = page.locator(sel)
                if loc.count():
                    first = loc.first
                    if first.is_visible():
                        return first
            except Exception:  # noqa: BLE001
                continue
        return None

    def _is_on_top(self, loc) -> bool:
        """这个元素在自己的中心点上是不是"最上层"（没有被别的层盖住）。

        抖音把登录框和验证框放在同一套组件容器里（class 前缀都是
        uc_verification_component），隐藏的那一层照样有尺寸、照样 is_visible，
        按容器做命中测试分辨不出来。只能拿**验证专属的文案**当锚点，
        看那个「点」到底落到了谁身上。
        """
        try:
            return bool(
                loc.evaluate(
                    """e => {
                        const r = e.getBoundingClientRect();
                        if (r.width < 10 || r.height < 5) return false;
                        const hit = document.elementFromPoint(
                            r.x + r.width / 2, r.y + r.height / 2);
                        if (!hit) return false;
                        let n = hit, guard = 0;
                        while (n && guard++ < 30) {
                            if (n === e) return true;
                            const root = n.getRootNode && n.getRootNode();
                            n = n.parentElement || (root && root.host) || null;
                        }
                        return false;
                    }"""
                )
            )
        except Exception:  # noqa: BLE001
            return False

    def _verify_active(self, page, comp=None) -> bool:
        """验证 UI 是否真的显示在最上层（而不是预挂载在登录框后面的隐藏层）。

        实测（2026-12-04）：登录弹窗一打开，「登录双重验证」这块 UI 就已经在
        DOM 里、Playwright 也认为它可见，但屏幕上显示的是二维码扫码页。
        按"存在即验证"判断会在扫码阶段就误判，然后去点看不见的按钮。

        判据：验证专属文案里任意一条，在自己的位置上命中了自己。
        """
        now = time.time()
        cached = getattr(self, "_active_cache", None)
        if cached and now - cached[0] < 0.8:
            return cached[1]

        # 便宜的预检：连验证组件容器都没有，就不用去逐个文案做命中测试了
        if comp is None:
            comp = self._verify_component(page)
        if comp is None:
            self._active_cache = (now, False)
            return False

        result = False
        for label in VERIFY_LANDMARKS:
            try:
                loc = page.get_by_text(label, exact=False)
                n = loc.count()
            except Exception:  # noqa: BLE001
                continue
            for i in range(min(n, 3)):
                el = loc.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    if self._is_on_top(el):
                        result = True
                        break
                except Exception:  # noqa: BLE001
                    continue
            if result:
                break
        self._active_cache = (now, result)
        return result

    def _component_text(self, comp) -> str:
        """读验证组件里的文字（locator 能穿透 shadow DOM）。"""
        try:
            return (comp.inner_text(timeout=800) or "").replace(" ", "")
        except Exception:  # noqa: BLE001
            return ""

    def _component_has_code_input(self, comp) -> bool:
        try:
            boxes = comp.locator("input")
            for i in range(min(boxes.count(), 8)):
                b = boxes.nth(i)
                if not b.is_visible():
                    continue
                typ = (b.get_attribute("type") or "").lower()
                if typ in ("button", "submit", "hidden", "checkbox", "radio"):
                    continue
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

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

        还必须**真的可见**才算在：抖音关掉扫码弹层后有时把那张 img 留在 DOM 里
        继续隐藏，只按 count() 判断的话会一直认为"码还在页面上"，验证页永远
        识别不出来（用户表现：扫完就卡死，什么都不再变化）。
        """
        want = self._qr_src
        if want:
            # 先用 Playwright 定位器：它能穿透 shadow DOM，而 evaluate 里的
            # document.querySelectorAll 穿不进去——抖音登录框是自定义元素，
            # 二维码就在它的 shadow root 里。之前只按 evaluate 判断，于是
            # 二维码明明显示着也报"不在页面上"，错判成"码已消失"。
            try:
                loc = page.locator(f'img[src="{want}"]')
                n = loc.count()
                for i in range(min(n, 3)):
                    el = loc.nth(i)
                    if not el.is_visible():
                        continue
                    box = el.bounding_box()
                    if box and box["width"] >= 20 and box["height"] >= 20:
                        return True
                if n:
                    return False
            except Exception:  # noqa: BLE001
                pass
            # evaluate 兜底（处理 src 被页面改写、或选择器转义异常的情况）
            try:
                found = page.evaluate(
                    """(w) => {
                        const imgs = document.querySelectorAll('img[src^="data:image"]');
                        for (const im of imgs) {
                            if (im.src !== w) continue;
                            const r = im.getBoundingClientRect();
                            if (r.width < 20 || r.height < 20) continue;
                            return true;
                        }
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
        """定位二次验证弹窗（<article>），找不到返回 None。

        判据分两层，避免两头都漏：
        - 强文案命中（身份验证 / 安全验证 / 获取短信验证码 …）；
        - 兜底：弹窗里有「验证码」输入框，且文字里有「验证」——有些灰度版本
          标题只写「请完成验证」，光靠固定文案表匹配不上。

        但必须先排掉登录弹窗：它本身也是 <article>，正文是「扫码登录 / 验证码登录 /
        密码登录 / 获取验证码 / 登录即代表同意用户协议」，既含"验证"又有验证码
        输入框，兜底判据会把它当成验证页（实测 2026-12-04 误判，导致一进页面
        就"进入二次验证"并去点登录表单里的获取验证码）。
        """
        try:
            articles = page.locator("article")
            total = articles.count()
        except Exception:  # noqa: BLE001
            return None

        best = None
        for i in range(min(total, 10)):
            art = articles.nth(i)
            try:
                if not art.is_visible():
                    continue
                text = art.inner_text(timeout=600)
            except Exception:  # noqa: BLE001
                continue
            if any(h in text for h in VERIFY_ARTICLE_HINTS):
                return art
            # 登录弹窗：跳过，别拿它的验证码输入框当证据
            if any(k in text for k in LOGIN_DIALOG_MARKERS):
                continue
            if best is None and "验证" in text:
                try:
                    if self._art_has_code_input(art):
                        best = art
                except Exception:  # noqa: BLE001
                    pass
        return best

    def _art_has_code_input(self, art) -> bool:
        """验证弹窗内部是否有可见的验证码输入框。

        必须限定在 article 内：登录弹窗的手机号 tab 常驻一个「请输入验证码」，
        全页搜永远为真，会把选择页误判成输码页从而永不代点。
        """
        try:
            boxes = art.locator("input")
            for i in range(min(boxes.count(), 8)):
                b = boxes.nth(i)
                if not b.is_visible():
                    continue
                typ = (b.get_attribute("type") or "").lower()
                if typ in ("button", "submit", "hidden", "checkbox", "radio"):
                    continue
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    # 枚举弹窗内与"短信验证码"相关的节点。
    # 注意关键词要放宽到「重新 / 已发送 / 秒」：按钮点下去后会变成
    # 「重新获取(59s)」，里面既没有"验证码"也没有"短信"，只按这两个词过滤
    # 会把倒计时状态整个过滤掉，于是把"已发出"误判成"没生效"。
    _SMS_BUTTON_JS = r"""
    (scope) => {
      const out = [];
      const KEY = /获取|发送|重发|重新|已发送|验证码|秒/;
      const walk = (root) => {
        let els;
        try { els = root.querySelectorAll('*'); } catch (e) { return; }
        for (const e of els) {
          const t = (e.textContent || '').replace(/\s+/g, '');
          if (t.length === 0 || t.length > 20) continue;
          if (!KEY.test(t)) continue;
          const r = e.getBoundingClientRect();
          if (r.width < 10 || r.height < 8) continue;
          let st;
          try { st = getComputedStyle(e); } catch (err) { continue; }
          if (st.visibility === 'hidden' || st.display === 'none' ||
              parseFloat(st.opacity || '1') < 0.05) continue;
          const cls = String(e.className || '');
          const disabled = !!e.disabled || e.getAttribute('aria-disabled') === 'true' ||
                           st.pointerEvents === 'none' || /disabled|is-disabled/i.test(cls);
          out.push({
            t: t, tag: e.tagName, cls: cls.slice(0, 60), disabled: disabled,
            kids: e.childElementCount,
            x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2),
            w: Math.round(r.width), h: Math.round(r.height),
          });
          if (e.shadowRoot) walk(e.shadowRoot);
        }
      };
      walk(scope);
      const seen = new Set();
      return out.filter(o => {
        const k = o.x + ':' + o.y;
        if (seen.has(k)) return false;
        seen.add(k); return true;
      });
    }
    """

    @staticmethod
    def _is_cooldown(text: str) -> bool:
        """这段文字是不是"重发倒计时"（如「53s后重新发送」「重新获取(59s)」）。

        实测坑：抖音把倒计时做在外层容器上，外层 div 没有 disabled 属性，
        只有里面那个 span 是 disabled-fYAMJx。按 disabled 判断会认为按钮
        可点，于是每 1.3 秒点一次倒计时按钮，白刷请求还可能触发频控。
        """
        t = (text or "").strip()
        if not t:
            return False
        if re.search(r"\d+\s*(s|S|秒)", t):
            return True
        return ("后重新发送" in t) or ("后重发" in t)

    @staticmethod
    def _is_trigger(text: str) -> bool:
        """这段文字是不是"发短信的按钮"。

        要排除掉一类长得像的说明文字：「已发送至 138****8888」也含"发送"，
        但它是手机号提示，点它没有任何反应（还可能选中一段文字）。
        """
        t = (text or "").strip()
        if not t:
            return False
        if t.startswith("已发送") or "至" in t:
            return False
        return ("获取" in t) or t.startswith("发送") or ("重发" in t) or ("重新发送" in t)

    @staticmethod
    def _looks_sent(texts) -> bool:
        """按钮是不是已经进入重发倒计时——这是"短信真的发出去了"的唯一证据。"""
        for t in texts:
            if not t:
                continue
            low = t.lower()
            if "重新" in t or "已发送" in t or "秒" in t or "s)" in low or "s）" in low:
                return True
        return False

    def _dialog_sms_buttons(self, art) -> list:
        try:
            return art.evaluate(self._SMS_BUTTON_JS) or []
        except Exception as exc:  # noqa: BLE001
            log.warning("枚举弹窗内验证码按钮失败：%s", type(exc).__name__)
            return []

    def _ensure_sms_sent(self, page, art) -> bool:
        """弹窗已进入输码页时，点「获取短信验证码」把短信真正发出去。

        这就是之前的死结：枚举候选时把含「获取 / 发送」的节点一律排除了
        （当时是为躲登录表单里那个「获取验证码」），可验证页上唯一的发送
        按钮恰好就叫「获取短信验证码」——程序从头到尾没点过它，所以短信
        一条都不来，用户看到的就是"卡在获取短信验证码"这一步。
        """
        now = time.time()
        # 短信一旦确认发出，就不再自动点第二次。
        # 重发会让上一条码失效——用户正对着手机找码时被换掉，等于永远登不上。
        # 要重发只能由用户点页面上的「发送短信验证码」按钮（那条路径会清掉此标记）。
        if self._sms_sent_at:
            return False

        # 最硬的证据：页面自己写着「短信已发送至 176******79」。
        # 比看按钮文案可靠得多——倒计时结束后按钮会变回「重新发送」，
        # 按按钮文案判断会以为"从没发过"（实测 2026-12-04）。
        head = self._component_text(art)
        if ("已发送至" in head) or ("验证码已发送" in head):
            self._sms_sent_at = now
            self.detail = "验证码已发送到手机，请填入短信验证码完成登录"
            log.info("页面显示「短信已发送至…」，标记已发出，等待用户填码")
            return False

        if self._sms_clicks >= 4:
            return False
        if now - getattr(self, "_last_sms_click", 0.0) < 5:
            return False

        btns = [b for b in self._dialog_sms_buttons(art) if b.get("t")]
        log.debug("弹窗内验证码相关节点：%s", btns)
        triggers = [b for b in btns if self._is_trigger(b["t"])]
        # 倒计时中的按钮不算"可点"：它只有标签变化，点了也没用
        enabled = [b for b in triggers
                   if not b.get("disabled") and not self._is_cooldown(b["t"])]
        if not enabled:
            # 只剩倒计时（「53s后重新发送」）说明短信其实已经发过，等用户填码
            if self._looks_sent([b["t"] for b in triggers]):
                if not self._sms_sent_at:
                    log.info("按钮处于重发倒计时，判定短信已发出，等待用户填码")
                self._sms_sent_at = self._sms_sent_at or now
                self.detail = "验证码已发送到手机，请填入短信验证码完成登录"
            else:
                log.info("弹窗内没有可点的发送按钮：%s", triggers)
            return False

        cand = min(enabled, key=lambda o: (o.get("kids", 0), o["y"]))
        try:
            # 容器（Xvfb 无窗口管理器）里 page.mouse.click 实测打不中按钮，
            # 日志显示"已点击"但页面毫无反应。先按文本用 DOM 事件点，
            # 失败才退回坐标点击。
            dom_hit = self._dom_click_text(art, cand["t"])
            if not dom_hit:
                page.mouse.move(cand["x"], cand["y"])
                page.wait_for_timeout(100)
                page.mouse.click(cand["x"], cand["y"])
            self._sms_clicks += 1
            self._last_sms_click = time.time()
            log.info("已点击「%s」(%d,%d) 第 %d 次（DOM=%s），等待短信下发",
                     cand["t"], cand["x"], cand["y"], self._sms_clicks, dom_hit)
        except Exception as exc:  # noqa: BLE001
            log.warning("点击验证码按钮失败：%s", exc)
            return False

        # 点完立刻回读按钮文字：变成「重新获取 / 已发送 / 59s」才算真的发出去了。
        # 没变多半是弹出了滑块或二次确认——存一份现场，下一轮才知道该干嘛。
        page.wait_for_timeout(1300)
        after = [b.get("t") for b in self._dialog_sms_buttons(art)]
        log.info("点击后按钮文字：%s", after)
        changed = self._looks_sent(after)
        if changed:
            self._sms_sent_at = time.time()
            self.detail = "短信验证码已发出，请查收手机短信并填入验证码"
            log.info("短信已发出（按钮进入重发倒计时）")
            self._capture_screen(page)
            return True

        log.warning("点了按钮但文字没进倒计时，可能弹出了滑块/二次确认，已存现场")
        if not self._verify_dumped_after:
            self._verify_dumped_after = True
            self._dump_verify(page, "after-sms")
        self.detail = "已点「获取短信验证码」，页面没有进入倒计时，请看下方画面"
        self._capture_screen(page)
        return True

    def _click_sms_option(self, page) -> bool:
        """推进二次验证里的短信这一步。返回 True 表示这一轮确实操作了页面。

        两种形态分开处理，之前混在一起就是"卡在获取短信验证码"的根因：
        A. 弹窗已在输码页（有验证码输入框）→ 点「获取短信验证码」把短信发出去；
           这个按钮名字里带「获取」，旧代码把它当噪声排除了，于是永远不发短信。
        B. 弹窗是选择验证方式的菜单 → 点「短信验证 / 接收短信验证码」那一项。

        注意不能用全页 _has_code_input 判断：登录弹窗手机号 tab 常驻一个
        "请输入验证码"框，全页看永远 True，会把选择页误判成输码页。
        实测坑：Playwright 的 text= 选择器点击"成功"但页面不动（同文案
        多节点、监听挂在外层行卡片），所以枚举真实可见节点后按坐标点。
        """
        # 优先认抖音自带的验证组件（shadow DOM 里的真实 UI），
        # 但它可能是预挂载在登录框后面的隐藏层——必须命中测试确认在最上层，
        # 否则会在扫码阶段盲点坐标，打到下面的登录表单上。
        comp = self._verify_component(page)
        if comp is not None and not self._verify_active(page, comp):
            comp = None
        # 其次才退回 <article> 兜底（老版本/其它灰度）
        scope = comp or self._verify_article(page)
        if scope is None:
            # 没有验证弹窗就什么都不点：全页乱点会点到登录表单里的
            # 「获取验证码」，把手机号登录流程搅乱
            return False

        # 情况 A：弹窗已经在输码页 → 该做的是「把短信发出去」。
        # 这里必须允许点「获取短信验证码」——它就是发短信的开关。
        if self._art_has_code_input(scope):
            return self._ensure_sms_sent(page, scope)

        # 情况 B：弹窗是"选择验证方式"菜单 → 点短信那一项。
        # 选项的顺序和文案都不固定（实测同一账号不同次进入，顺序会变，
        # 文案也有「接收短信验证码 / 手机短信验证 / 短信验证登录」等多种），
        # 所以不能按固定文案或固定位置点：枚举菜单里所有可点的行，按语义
        # 打分挑出短信行，逐个试，点到真正进入输码页为止。
        # 用 Playwright 定位器而不是 document.querySelectorAll：菜单项在
        # 自定义元素的 shadow root 里，evaluate 里的选择器根本进不去
        # （实测：页面上明明有「接收短信验证码」，全页枚举出来是空的）。
        if self._sms_clicks >= 6:
            return False
        if time.time() - getattr(self, "_last_sms_click", 0.0) < 5:
            return False

        candidates = self._sms_option_candidates(scope)
        if not candidates:
            log.info("验证菜单里没找到可点的短信行；组件文字=%r",
                     self._component_text(scope)[:300])
            return False

        log.info("验证菜单候选行：%s",
                 [(c["text"][:24], c["score"]) for c in candidates])

        for cand in candidates:
            el, label, score = cand["el"], cand["text"], cand["score"]
            if score <= 0:
                continue
            try:
                el.scroll_into_view_if_needed(timeout=1500)
            except Exception:  # noqa: BLE001
                pass
            # DOM 优先：容器里 el.click() 实测"成功但没反应"，DOM 事件才生效
            clicked = self._dom_click_el(el)
            if not clicked:
                try:
                    el.click(timeout=3000)
                    clicked = True
                except Exception as exc:  # noqa: BLE001
                    log.info("点击候选行「%s」失败：%s", label[:20], type(exc).__name__)
            self._sms_clicks += 1
            self._last_sms_click = time.time()
            log.info("已点击验证方式「%s」第 %d 次（DOM=%s）",
                     label[:20], self._sms_clicks, clicked)
            page.wait_for_timeout(1500)
            # 点完必须回读：菜单项点了没反应（坐标偏移/监听在别的层）时
            # 旧代码直接 return True，于是每轮都"点成功"，短信永远不发。
            if self._left_option_menu(scope):
                log.info("已进入输码页（点击生效）")
                return True
            log.warning("点击「%s」后仍停在选择页，改用鼠标点击兜底", label[:20])
            try:
                el.click(timeout=2500)
                page.wait_for_timeout(1500)
                if self._left_option_menu(scope):
                    log.info("鼠标兜底点击「%s」生效", label[:20])
                    return True
            except Exception as exc:  # noqa: BLE001
                log.info("鼠标兜底点击「%s」失败：%s", label[:20], type(exc).__name__)
            log.warning("「%s」的两种点击都没生效，换下一行", label[:20])

        return False

    # 语义打分：只要行的文字里带「短信」就优先，刷脸/密码直接排除。
    # 这样「接收短信验证码」排在第一，「发送短信验证」（输码页里的重发按钮）
    # 也能被识别；顺序变化、文案微调都不影响。
    @staticmethod
    def _sms_row_score(text: str) -> int:
        t = (text or "").replace(" ", "")
        if not t:
            return 0
        if "刷脸" in t or "密码" in t:
            return -1
        if "短信" in t and ("验证" in t or "接收" in t):
            return 3
        if "短信" in t:
            return 2
        if "验证码" in t:
            return 1
        return 0

    def _sms_option_candidates(self, scope) -> list[dict]:
        """枚举验证方式菜单里的可点行，按与短信的相关度排序。

        行容器的 class 名随灰度会变（实测 uc_verification_component_list_item-XXXX），
        所以用属性包含匹配；再退到 role=button / li。父子节点会重复命中，
        按坐标去重，只保留最外层可见的行。
        """
        rows: list[dict] = []
        seen: set[tuple[int, int]] = set()
        handles = []
        for sel in ("[class*='list_item']", "[role='button']", "li"):
            try:
                loc = scope.locator(sel)
                n = min(loc.count(), 12)
            except Exception:  # noqa: BLE001
                continue
            for i in range(n):
                handles.append(loc.nth(i))
        for el in handles:
            try:
                if not el.is_visible():
                    continue
                box = el.bounding_box()
                if not box or box["height"] < 28 or box["width"] < 100:
                    continue
                # 只按左下角去重：内层文本节点/图标与整行不同高度，
                # 用 y 近似即可把同一行归并。
                key = (round(box["x"]), round(box["y"]))
                if key in seen:
                    continue
                text = (el.inner_text() or "").strip().replace("\n", " ")
                if not text:
                    continue
                seen.add(key)
                rows.append({"el": el, "text": text,
                             "score": self._sms_row_score(text)})
            except Exception:  # noqa: BLE001
                continue
        rows.sort(key=lambda r: -r["score"])
        return rows

    def _left_option_menu(self, scope) -> bool:
        """是否已离开"选择验证方式"菜单（进入输码页 / 短信已发出）。"""
        try:
            if self._art_has_code_input(scope):
                return True
        except Exception:  # noqa: BLE001
            pass
        text = ""
        try:
            text = self._component_text(scope) or ""
        except Exception:  # noqa: BLE001
            pass
        return any(k in text for k in ("短信已发送至", "重新发送", "请输入验证码"))

    # 选择页的监听不在文本节点上，Playwright 按坐标点又可能因页面缩放而偏移。
    # 兜底直接对菜单行元素（及其祖先链）派发一整套指针事件，让 React 的
    # 合成事件收到——不依赖鼠标坐标，也不依赖文本节点的层级。
    _DOM_CLICK_EL_JS = r"""
    (el) => {
      const targets = [el];
      let p = el;
      for (let i = 0; i < 6 && p; i++) {
        p = p.parentElement;
        if (p) targets.push(p);
      }
      for (const t of targets) {
        const r = t.getBoundingClientRect();
        const base = {
          bubbles: true, cancelable: true, view: window,
          clientX: r.x + r.width / 2, clientY: r.y + r.height / 2,
        };
        for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
          const ev = type.startsWith('pointer')
            ? new PointerEvent(type, Object.assign({ pointerId: 1, isPrimary: true }, base))
            : new MouseEvent(type, base);
          t.dispatchEvent(ev);
        }
      }
      return targets.length;
    }
    """

    def _dom_click_el(self, el) -> bool:
        try:
            return bool(el.evaluate(self._DOM_CLICK_EL_JS))
        except Exception as exc:  # noqa: BLE001
            log.info("DOM 兜底点击异常：%s", type(exc).__name__)
            return False

    # React 受控输入框：直接 el.value = x 会被 onChange 回写覆盖，
    # 必须走原生 setter 再派发 input 事件，React 才认这次修改。
    _NATIVE_SET_VALUE_JS = r"""
    (el, value) => {
      const proto = (el instanceof HTMLTextAreaElement)
        ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const desc = Object.getOwnPropertyDescriptor(proto, 'value');
      el.focus();
      if (desc && desc.set) desc.set.call(el, ''); else el.value = '';
      el.dispatchEvent(new Event('input', { bubbles: true }));
      if (desc && desc.set) desc.set.call(el, value); else el.value = value;
      for (const t of ['input', 'change', 'keyup']) {
        el.dispatchEvent(new Event(t, { bubbles: true }));
      }
      return el.value || '';
    }
    """

    def _native_set_value(self, el, value: str) -> str:
        try:
            return str(el.evaluate(self._NATIVE_SET_VALUE_JS, value) or "")
        except Exception as exc:  # noqa: BLE001
            log.info("原生赋值失败：%s", type(exc).__name__)
            return ""

    def _submit_verify(self, scope, otp) -> bool:
        """点验证码弹窗里的「验证」按钮。

        优先 DOM 事件：容器里鼠标点击实测打不中（点了页面没反应），
        而 DOM click 能正常触发 React 的 onClick。按钮禁用时跳过，
        避免空点耗掉一轮。
        """
        for label in ("验证", "确定", "下一步", "提交", "登录"):
            try:
                loc = scope.get_by_text(label, exact=True)
                n = min(loc.count(), 4)
            except Exception:  # noqa: BLE001
                continue
            for i in range(n):
                btn = loc.nth(i)
                try:
                    if not btn.is_visible():
                        continue
                    box = btn.bounding_box()
                    if not box or box["height"] < 24:
                        continue
                    disabled = btn.evaluate(
                        "el => !!(el.disabled || el.getAttribute('aria-disabled') === 'true')"
                    )
                    if disabled:
                        log.info("按钮「%s」仍是禁用态，先不点", label)
                        continue
                    if self._dom_click_el(btn):
                        log.info("已用 DOM 事件提交「%s」", label)
                        return True
                    btn.click(timeout=2000)
                    log.info("已用鼠标提交「%s」", label)
                    return True
                except Exception as exc:  # noqa: BLE001
                    log.info("点「%s」失败：%s", label, type(exc).__name__)
                    continue
        try:
            otp.press("Enter")
            log.info("已按回车提交")
            return True
        except Exception:  # noqa: BLE001
            return False

    _DOM_FIND_TEXT_JS = r"""
    (scope, needle) => {
      const hits = [];
      const walk = (root) => {
        for (const el of root.querySelectorAll('*')) {
          if (el.shadowRoot) walk(el.shadowRoot);
          const t = (el.innerText || '').trim();
          if (!t || t.length > 40) continue;
          if (t.indexOf(needle) >= 0) hits.push(el);
        }
      };
      try { walk(scope); } catch (e) { return 0; }
      if (!hits.length) return 0;
      const el = hits[hits.length - 1];
      const targets = [el];
      let p = el;
      for (let i = 0; i < 6 && p; i++) {
        p = p.parentElement;
        if (p) targets.push(p);
      }
      for (const t of targets) {
        const r = t.getBoundingClientRect();
        if (r.width < 1 || r.height < 1) continue;
        const base = {
          bubbles: true, cancelable: true, view: window,
          clientX: r.x + r.width / 2, clientY: r.y + r.height / 2,
        };
        for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
          const ev = type.startsWith('pointer')
            ? new PointerEvent(type, Object.assign({ pointerId: 1, isPrimary: true }, base))
            : new MouseEvent(type, base);
          t.dispatchEvent(ev);
        }
      }
      return targets.length;
    }
    """

    def _dom_click_text(self, scope, needle: str) -> bool:
        try:
            return bool(scope.evaluate(self._DOM_FIND_TEXT_JS, needle))
        except Exception as exc:  # noqa: BLE001
            log.info("按文本 DOM 点击「%s」异常：%s", needle[:16], type(exc).__name__)
            return False

    def _detect_verify(self, page) -> dict | None:
        """页面是否停在二次验证步骤；返回给前端的描述。

        实测坑：登录弹窗（手机号登录 tab）本身就带「请输入验证码」，和真正的
        验证页长得一样，只看输入框必然误判。所以判定顺序是：
          1) 出现「已扫码 / 请在手机上确认」→ 直接进验证阶段（手机确认型）；
          2) 出现强验证字样（身份验证 / 验证码已发送 / 接收短信…）→ 验证页；
          3) 还挂着二维码、或同时有手机号框 + 验证码框 → 这是登录表单，继续等扫码。
        这里只"看见"验证步骤，不做任何绕过——验证必须由账号主人完成。
        """
        # 抖音的登录/验证组件是自定义元素，文字都在 shadow root 里，
        # body.innerText 看不到。判定必须把 shadow 文本也算进去。
        text = (self._page_text(page) + "\n" + self._shadow_text(page)).replace(" ", "")
        qr_present = self._qr_present(page)
        hit = next((h for h in VERIFY_TEXT_HINTS if h.replace(" ", "") in text), None)

        # 验证组件可能只是"预挂载"在登录框后面，必须命中测试确认它在最上层
        # 才算真的进入验证——否则扫码阶段就会被误判（实测 2026-12-04）。
        comp = None
        try:
            comp = self._verify_component(page)
            verify_active = bool(comp) and self._verify_active(page, comp)
        except Exception:  # noqa: BLE001
            verify_active = False
        if not verify_active:
            comp = None
        comp_text = self._component_text(comp) if comp is not None else ""

        # 输入框是否存在要按"验证组件内"算：登录表单那些 input 也在 shadow 里，
        # 全页搜会给所有场景都返回 True，needCode 就永远为真、前端一直显示填码框。
        if comp is not None:
            has_code = self._component_has_code_input(comp)
        else:
            has_code = self._has_code_input(page)
        has_phone = self._has_phone_input(page)
        try:
            has_dialog = self._verify_article(page) is not None
        except Exception:  # noqa: BLE001
            has_dialog = False

        phone_hits = ("扫描成功", "扫码成功", "请在手机上确认", "在手机上确认",
                      "需在手机上进行确认", "打开抖音App", "确认登录")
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
        # 2) 验证组件确实盖在最上层 → 二次验证
        elif verify_active:
            kind = "code" if (has_code or "验证码" in comp_text) else "other"
        # 3) 我们发出的二维码还挂在页面上 → 一定是"等扫码"。登录弹窗的
        #    手机号 tab 自带「获取验证码」字样（实测 2026-12-03 误判现场），
        #    它出现在等码阶段属于正常，绝不能当成验证页。
        elif qr_present:
            return None
        # 4) 码已离屏 + 强验证字样 → 真正的验证页
        elif (hit := next((h for h in strong_hits if h in text), None)):
            kind = "code" if (has_code or "验证码" in hit) else "other"
        elif has_code and not has_phone:
            kind = "code"
        else:
            # 二维码没了但也没有验证信号：可能只是弹窗关闭/页面跳转，继续等
            return None

        if kind == "code" and has_code:
            hint = "验证码已发送到手机，请填入短信验证码完成登录"
        elif kind == "code":
            hint = "页面要求输入验证码，但没定位到输入框，请对照下方画面操作"
        elif kind == "phone":
            hint = "已扫码，请在手机抖音上确认登录"
        elif "接收短信" in comp_text and not has_code:
            # 「登录双重验证」选择页：短信不会自己发，要点「接收短信验证码」
            hint = "已进入登录双重验证，正在自动选择「接收短信验证码」，请留意手机短信"
        elif "双重验证" in comp_text or "身份确认" in comp_text:
            hint = "已触发登录双重验证，正在自动选择「接收短信验证码」，请留意手机短信"
        else:
            hint = f"页面要求额外验证（{hit}），请看下方画面按提示操作"
        return {
            "kind": kind,
            "needCode": has_code,
            "hasPhoneInput": has_phone,
            "qrPresent": qr_present,
            "hasDialog": has_dialog,
            "hasComponent": bool(comp),
            "componentText": comp_text[:200],
            "url": (getattr(page, "url", "") or "")[:200],
            "hint": hint,
            "matched": hit or (comp_text[:20] if comp_text else None),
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

        首选：在验证组件内部按语义找输入框和「验证」按钮。
        为什么不能用全页/全页 evaluate：验证 UI 在自定义元素的 shadow root 里，
        `document.querySelectorAll('input')` 一个都看不到；登录表单的同名输入框
        又在外层，全页搜必然填错框。Playwright 的 locator 能穿透 shadow DOM。
        兜底：枚举可见输入框（穿透 shadow）按坐标点进去键盘输入。
        """
        code = self._pending_code
        if not code:
            return
        self._pending_code = None

        scope = self._verify_component(page) or self._verify_article(page)
        if scope is not None:
            try:
                otp = None
                boxes = scope.locator("input")
                for i in range(min(boxes.count(), 8)):
                    b = boxes.nth(i)
                    if not b.is_visible():
                        continue
                    typ = (b.get_attribute("type") or "").lower()
                    if typ in ("button", "submit", "hidden", "checkbox", "radio"):
                        continue
                    otp = b
                    break
                if otp is not None:
                    log.info("选中输码框：placeholder=%r aria=%r type=%r",
                             otp.get_attribute("placeholder"), otp.get_attribute("aria-label"),
                             otp.get_attribute("type"))
                    # 容器（Xvfb 无窗口管理器）里 Playwright 的真实鼠标点击/键盘
                    # 焦点经常打不中目标，input 里留不下值——截图实测输码框是空的，
                    # 于是「验证」按钮一直禁用。改成：focus() 拿焦点 + 原生 setter
                    # 写值 + 派发 input 事件（React 受控组件也认），不依赖坐标。
                    try:
                        otp.focus()
                    except Exception:  # noqa: BLE001
                        log.info("输码框 focus 失败，继续尝试赋值")
                    got = self._native_set_value(otp, code)
                    if got != code:
                        log.info("原生赋值后值为 %r，补一次键盘输入", (got or "")[:12])
                        try:
                            otp.fill("")
                            otp.type(code, delay=60)
                        except Exception as exc:  # noqa: BLE001
                            log.info("键盘输入失败：%s", type(exc).__name__)
                        try:
                            got = otp.input_value()
                        except Exception:  # noqa: BLE001
                            got = ""
                    log.info("输码框当前值：%r", (got or "")[:12])
                    page.wait_for_timeout(300)
                    submitted = self._submit_verify(scope, otp)
                    self.detail = "验证码已提交，等待验证结果…"
                    log.info("验证码已在验证组件内提交（%d 位，点按钮=%s）", len(code), submitted)
                    page.wait_for_timeout(1500)
                    self._code_tries = 0
                    return
            except Exception as exc:  # noqa: BLE001
                log.warning("验证组件内代填失败，转坐标兜底：%s", type(exc).__name__)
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
        """在 deadline 前把二维码抓下来；一轮 25 秒，到点重载换入口重试。

        必须检查 _cancelled：cancel() 只改 self.deadline，而这里的 deadline 是
        调用方传死的（anchor+180）。不检查的话，用户点「重新开始」后旧会话
        还要占着浏览器槽跑满 180 秒，新会话在外面排队静默，表现为"点了没反应"。
        """
        open_rounds = 0  # 连续"弹层开着但码未出"的轮数（防假阳性不刷新）
        while time.time() < deadline and not self._cancelled:
            round_end = min(deadline, time.time() + QR_ROUND_SECONDS)
            while time.time() < round_end and not self._cancelled:
                page.wait_for_timeout(1500)
                if self._extract_qr(page):
                    return True
            if self._cancelled or time.time() >= deadline:
                break
            self.attempts += 1
            # 弹层开着、只是码还没渲染出来：先别重载——重载会把渲染到一半的
            # 码冲掉，慢机上表现就是"一轮轮重载、码永远差一步"。但最多等
            # 3 轮（约 75 秒），防止弹层判定假阳性导致整个 180 秒都不刷新。
            if self._login_dialog_open(page):
                open_rounds += 1
                if open_rounds < 3:
                    log.info("第 %d 轮弹层已开但码未出（URL %s），继续等待不重载",
                             self.attempts, page.url)
                    continue
                log.info("第 %d 轮弹层开着但 %d 轮都没出码，改为重载",
                         self.attempts, open_rounds)
            else:
                log.info("第 %d 轮未取到二维码（URL %s），重载重试",
                         self.attempts, page.url)
            open_rounds = 0
            try:
                page.goto(client.CHAT_URL, wait_until="domcontentloaded", timeout=45000)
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
            page.goto(client.CHAT_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            if self._cancelled:
                raise  # 浏览器被 cancel 杀了，交外层安静收尾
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
            if self._cancelled:
                # 排队时就被 force 重试顶掉了：浏览器都别开，直接让位
                log.info("会话 %s 启动前已取消，跳过开浏览器", self.token)
                self._finish("expired", "已取消，正在重新发起")
                return
            # 登录页必须保留图片：二维码就是图片，拦了就扫不到码
            with open_browser(self.account_id, headless=False) as ctx:
                self._browser_up = True
                if self._cancelled:
                    # 取消发生在"槽位到手、浏览器刚起"的窗口里：立刻关掉走人
                    log.info("会话 %s 开浏览器后被取消，立即关闭", self.token)
                    self._finish("expired", "已取消，正在重新发起")
                    return
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                # 登录页资源全掐：视频/音频/字体/图片（二维码是 data: 内嵌，
                # 不走网络，实测全拦后照常出码可扫）——慢机上少扛 70 多张封面图
                client.block_media(page)

                if has_session_cookie(ctx):
                    if self._relogin:
                        # 强制重新登录：旧 session 可能已被服务端降级
                        # （cookie 在但会话列表不正常），清掉才有码可扫。
                        ctx.clear_cookies()
                        log.info("强制重新登录：已清除旧会话 cookie（profile: %s）",
                                 profile_dir(self.account_id))
                    else:
                        self._finish("ok", f"已有登录态，无需扫码（{profile_dir(self.account_id)}）")
                        return

                # 直接进登录入口（/chat 未登录自动弹登录框，2026-12-16 探针
                # 实测 7 秒），不走"先开首页再点消息入口"：首页内容未加载完时
                # 点击经常不弹窗，二维码就一直出不来；且首页是全站最重的页面，
                # 弹层压在它上面码被渲染拖死。
                try:
                    page.goto(client.CHAT_URL, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(2500)
                except Exception as exc:  # noqa: BLE001
                    if self._cancelled:
                        # 浏览器被 cancel 直接结束，TargetClosed 是预期，
                        # 别报"打开登录页失败"误导排查
                        raise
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
                    if self._cancelled:
                        # 用户点了「重新开始」：直接收尾释放浏览器槽，
                        # 别再 dump 现场图、也别报"180 秒没拿到码"误导人
                        log.info("会话 %s 等码阶段被取消，立即收尾", self.token)
                        self._finish("expired", "已取消，正在重新发起")
                        return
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
                    # 验证页可能被抖音开在新标签里：每轮重新选一次该盯哪个页面
                    page = self._current_page(ctx, page)
                    if has_session_cookie(ctx):
                        # 让 cookie / localStorage 落盘，否则关掉浏览器就丢了
                        page.wait_for_timeout(2500)
                        self._finish("ok", f"登录成功（profile: {profile_dir(self.account_id)}）")
                        return

                    verify = self._detect_verify(page)
                    if verify is not None:
                        # 只在"形态"变化时打日志：verify 里带 componentText（含倒计时秒数），
                        # 整块比较会每秒都判定为变化，日志刷屏还拖慢轮询。
                        key = (verify.get("kind"), verify.get("needCode"), verify.get("hasComponent"))
                        prev = self.verify or {}
                        prev_key = (prev.get("kind"), prev.get("needCode"), prev.get("hasComponent"))
                        if self.state != "verify" or key != prev_key:
                            log.info("进入二次验证 %s",
                                     {k: verify.get(k) for k in
                                      ("kind", "needCode", "hasComponent", "componentText", "hint")})
                        if not self._verify_dumped:
                            # 进验证态的第一时间存现场：此刻 DOM 还是原始结构，
                            # 再晚就可能被我们自己的点击改掉
                            self._verify_dumped = True
                            self._dump_verify(page, "in")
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
                            if not self._verify_dumped_after:
                                # 点完再看一眼：点了到底有没有让页面变化，靠这个判断
                                self._verify_dumped_after = True
                                self._dump_verify(page, "after-click")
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
                        self._verify_dumped = False
                        self._verify_dumped_after = False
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
                        # 码没了但我们又说不出这是什么页面——正是"卡住"的形态。
                        # 把完整 DOM 存下来，之后按真实结构改判断，不用再猜。
                        if not self._verify_dumped:
                            self._verify_dumped = True
                            self._dump_verify(page, "qrgone")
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
            if self._cancelled:
                # cancel 直接结束了浏览器，Playwright 抛 TargetClosed 属预期：
                # 别刷异常栈，也别把旧会话标成 failed 让排查的人误会
                log.info("会话 %s 已取消、浏览器已结束，安静收尾（%s: %s）",
                         self.token, type(exc).__name__, exc)
                self._finish("expired", "已取消，正在重新发起")
            else:
                self._finish("failed", f"{type(exc).__name__}: {exc}")
                log.exception("登录流程异常")


_SESSIONS: dict[str, LoginSession] = {}
_LOCK = threading.Lock()


def start_login(account_id: str, *, force: bool = False, relogin: bool = False) -> LoginSession:
    with _LOCK:
        old = _SESSIONS.get(account_id)
        if old and _active(old) and not force:
            return old
        if old and _active(old) and force:
            # 用户不想等这轮了：让旧会话尽快收尾，别把账号锁占满 3 分钟
            old.cancel()
        sess = LoginSession(account_id, relogin=relogin)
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
