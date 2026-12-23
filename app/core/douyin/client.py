"""抖音网页版私信操作：登录判定、会话定位、火花状态读取、发消息与原生表情。

页面是 www.douyin.com 首页里的私信浮层（[data-e2e="im-dialog"]），
不是 creator.douyin.com 的创作者私信后台——后者是创作者与粉丝的消息管理，
和好友之间的火花（连续互动）是两套东西。

火花在 DOM 里叫 streak：会话项里的
    <div class="commonStreakstreakContainer">
      <img class="commonStreakicon" src=".../flame_icon/normal/{normal,gray}_normal.png">
      <div class="commonStreaknormalText"> 417 </div>
    </div>
图标文件名带 gray 表示已熄灭，文字颜色为灰；点亮时图标为 normal、文字为橙红 rgb(255,94,0)。
所以不需要猜——火花是否续上，可以直接从页面读回来。

抖音 IM 走 WebSocket + protobuf（imapi.douyin.com），没有可用的 HTTP 发送接口，
因此"服务端确认"这一级证据拿不到。证据改用：气泡回显 + 无失败标记。
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass

from utils.logging import get_logger

log = get_logger("douyin.client")

HOME_URL = "https://www.douyin.com/jingxuan"
# 登录入口用 user/self：未登录时它是登录墙——页面几乎不渲染内容，登录弹层
# 自动弹出，比首页轻得多。实测（2026-12-07 有头探测）：图片请求 18 vs 72、
# 弹层出现 6.2s vs 20.6s、二维码就绪 7.7s vs 22.7s。
# 旧入口 /?modal_id=login 会重定向到 /jingxuan——弹层压在全站最重的信息流上，
# 慢机上渲染被抢，码迟迟出不来（2026-12-07 新装飞牛 180 秒取不到码的嫌疑之一）。
# 2026-12-16 起登录链首选换成 CHAT_URL（探针实测更快），user/self 降为第 1 级
# 兜底；open_im 轻入口链里它仍是 /chat 之后的第 1 级，两处用途不变。
LOGIN_URL = "https://www.douyin.com/user/self?from_tab_name=main&showTab=recommend"
# 旧 deep-link 保留兜底：自动弹层入口都没开时再试它（它自己也会点右上角登录按钮）
LOGIN_URL_FALLBACK = "https://www.douyin.com/?modal_id=login"
# /chat 整页 IM（2026-12-16 探针 v11 实测）：登录态下会话列表就是页面本体，
# 不需要找 im-entry、不需要点浮层——实测 12 项会话 / 7.5 秒渲染 / 18 张图
# （user/self 同样 18 张，但还要额外等入口渲染 8~60 秒再点击）。未登录时
# 该页不渲染会话列表，自动落回下面的轻入口链，所以它只是加速级不是必经级。
# 同日登录页三段对照探针：/chat 未登录自动弹层 7.0s + 二维码 2.0s（同轮
# user/self 9.0s、deep-link 6.0s）→ 兼作登录链首选，扫码落地即会话列表。
CHAT_URL = "https://www.douyin.com/chat"
# /chat 级轮询拍数：2 秒/拍 × 10 拍 = 20 秒上限，命中即返回。
# 预算来历（2026-12-16 A/B 对照探针）：渲染基准 6.9~8.7 秒（放行/拦截两组
# 实测），首轮生产固定 6+5=11 秒贴着上限、波动超时就 miss 降级——改为
# 轮询后期望 ~9 秒命中返回（比固定两拍还早），真不出才等满 20 秒降级。
CHAT_POLL_ROUNDS = 10

# 登录态被服务端降级的判定线（2026-12-23 事故取证）：正常账号会话列表 12+ 项，
# 降级态只回 4 项、昵称变成未解析的 19 位数字 ID。基线 12 / 退化 4 取中间 8：
# 低于它说明列表明显偏少，按「疑似降级」改判，别再报普通的"找不到昵称"——
# 那会误导用户去改昵称，而真正要做的动作是重新扫码登录。
DEGRADED_CONVERSATION_MIN = 8
# 降级态的第二个信号：服务端不回资料时昵称是纯数字串（抖音号/用户 ID），
# 正常昵称极少有 10+ 位纯数字的。数量够但名字大面积是数字 ID，同样算降级。
_DEGRADED_ID_NAME_RE = re.compile(r"^\d{10,}$")


def looks_degraded(names) -> bool:
    """登录态是否疑似被服务端降级。

    两个信号（2026-12-23 取证）：
      ① 会话数低于 DEGRADED_CONVERSATION_MIN 判定线；
      ② 昵称大面积变成 10+ 位纯数字 ID（服务端不解析资料时的形态）。
    只用于「失败后的改判提示」与「抓取健康度」，不影响匹配成功的发送。
    """
    names = [n for n in names if n]
    if len(names) < DEGRADED_CONVERSATION_MIN:
        return True
    digits = sum(1 for n in names if _DEGRADED_ID_NAME_RE.match(n.strip()))
    return digits >= 2 and digits * 2 >= len(names)

IM_ENTRY = '[data-e2e="im-entry"]'
# 抖音 2026-12 改版（NAS 现场 2026-12-08 取证）：部分 profile 顶栏私信入口的
# data-e2e="im-entry" 消失（count=0），但 body 文本里顶栏"通知 消息 投稿"
# 明明白白有"消息"两字——不是没渲染，是选择器过时。按优先级逐个试，最后用
# 文字精确匹配兜底。保留 IM_ENTRY 原值给 login.py 用，别动它。
IM_ENTRY_CANDIDATES = (
    IM_ENTRY,                                              # 老版（本地秒出的结构）
    '[data-e2e="message-entry"]',                          # 可能的改版值
    '[data-e2e="msg-entry"]',
    'xpath=//*[normalize-space(text())="消息"]/..',        # 顶栏"消息"的可点父容器
)
IM_DIALOG = '[data-e2e="im-dialog"]'
CONV_ITEM = '[data-e2e="conversation-item"]'
CONV_TITLE = '[class*="Itemtitle"]'
INPUT_SELECTOR = '[data-e2e="msg-input"] [contenteditable="true"]'
BUBBLE_SELECTOR = '[data-e2e="msg-item-content"]'

# 字号单位是 CSS 像素，容器内固定视口，这些只是兜底等待时间
OPEN_IM_WAIT_MS = 7000
OPEN_CONV_WAIT_MS = 4500
SEND_WAIT_MS = 10000


def _debug_shot(page, tag: str) -> None:
    """发送链路失败现场截图（CDP 直拍，绕开 document.fonts.ready 卡死）。"""
    try:
        import base64
        import pathlib

        out = pathlib.Path(os.getenv("SPARKFLOW_QR_DIR", "/app/var/douyin-qr"))
        out.mkdir(parents=True, exist_ok=True)
        cdp = page.context.new_cdp_session(page)
        data = cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": 70})
        cdp.detach()
        p = out / f"send-debug-{tag}-{time.strftime('%H%M%S')}.jpg"
        p.write_bytes(base64.b64decode(data["data"]))
        log.info("已保存发送失败现场截图：%s", p.name)
    except Exception:  # noqa: BLE001
        log.exception("保存发送失败截图失败（不影响主流程）")
    # 取证焦点：回车没送达的头号嫌疑是"焦点不在输入框"，把 activeElement
    # 打进日志，下次失败不用再靠截图猜。
    try:
        ae = page.evaluate(
            """() => {
                const el = document.activeElement;
                if (!el) return 'null';
                return [el.tagName,
                        el.getAttribute('data-e2e') || '',
                        String(el.className || '').slice(0, 80),
                        (el.innerText || '').slice(0, 20)].join(' | ');
            }"""
        )
        log.info("失败现场 activeElement：%s", ae)
    except Exception:  # noqa: BLE001
        log.info("失败现场 activeElement 读取失败")

# 抖音 2026-12 登录/验证墙文案（本地探针 2026-12-08 实测：点顶栏"消息"后
# 依次弹「登录后即可查看私信消息/立即登录」→「登录双重验证…接收短信验证码/
# 手机刷脸验证/验证登录密码」）。旧词表只有"登录后查看"，匹配不上
# "登录后即可查看私信消息"，导致明明弹了登录墙却报 unknown 空转三轮。
LOGIN_TEXTS = (
    "扫码登录", "验证码登录", "手机号登录", "登录后查看", "立即登录",
    "登录后即可查看私信消息", "登录后即可查看", "登录后即可观看",
    "登录双重验证", "当前账号已开启登录双重验证", "接收短信验证码",
    "短信验证码", "手机刷脸验证", "验证登录密码", "短信已发送至",
    "请完成验证", "未完成验证", "完成验证", "身份验证", "安全验证",
)
# 这些词单独出现不足以判 need_login（"验证"太泛），只作 LOGIN_TEXTS 之外的
# 二次确认：命中 2 个及以上才认，避免误伤正常私信页面里的某个"验证"字样。
ZWSP = "\u200b\u200c\u200d"


@dataclass
class LoginState:
    state: str  # logged_in | need_login | unknown
    detail: str = ""


@dataclass
class Streak:
    """一个会话的火花状态。days=0 表示没有火花标识。"""

    days: int = 0
    lit: bool = False

    @property
    def exists(self) -> bool:
        return self.days > 0

    def __str__(self) -> str:
        if not self.exists:
            return "无火花"
        return f"{'点亮' if self.lit else '已熄灭'} {self.days} 天"


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").replace("\u00a0", ""))


def _visible_text(page, limit: int = 800) -> str:
    try:
        return page.locator("body").inner_text(timeout=3000)[:limit]
    except Exception:  # noqa: BLE001
        return ""


# profile 里真正代表"已登录"的 cookie（与 session.SESSION_COOKIE_NAMES 一致，
# 这里本地复制一份，避免 client <-> session 互相 import）。
_LOGIN_COOKIE_NAMES = ("sessionid", "sessionid_ss", "sid_tt")


def _has_login_cookie(page) -> bool | None:
    """从已打开的 context 直接读 cookie，不依赖页面渲染。

    返回 True/False；读不到 context（测试假页面、CDP 引擎）时返回 None，
    调用方遇到 None 走原来的页面判定，保证老链路不变。
    """
    try:
        ctx = getattr(page, "context", None)
        if ctx is None:
            return None
        names = {c.get("name") for c in ctx.cookies()}
    except Exception:  # noqa: BLE001
        return None
    return bool(names & set(_LOGIN_COOKIE_NAMES))


def _find_im_entry(page):
    """按 IM_ENTRY_CANDIDATES 顺序找私信入口，返回第一个可见元素。

    抖音不同 profile 命中不同 DOM 结构（A/B 灰度，cookie 里有 strategyABtestKey）：
    本地 profile 是老版 data-e2e="im-entry"，NAS 上的 profile 这个属性整个没了，
    但顶栏"消息"文字一定在。逐个候选试、取可见节点，谁先中谁上。
    """
    for sel in IM_ENTRY_CANDIDATES:
        try:
            loc = page.locator(sel)
            for i in range(min(loc.count(), 5)):
                node = loc.nth(i)
                if node.is_visible():
                    return node
        except Exception:  # noqa: BLE001
            continue
    return None


def _im_scene(page, tag: str) -> str:
    """私信失败现场取证（2026-12-08）。

    NAS 上"轻入口点得开、会话列表却不出"，本地却秒出——差别不在等待时长，
    在页面到底渲染成了什么样。这里把 URL / cookie / 页面文字 / iframe / 关键
    节点可见性一次性打进日志，下次不用靠猜，也不用先存图再肉眼看。
    全程 try/except，任何一项取不到都不影响主流程。
    """
    parts: list[str] = [f"scene={tag}"]

    def _grab(label: str, fn) -> None:
        try:
            parts.append(f"{label}={fn()}")
        except Exception as exc:  # noqa: BLE001
            parts.append(f"{label}=<{type(exc).__name__}>")

    _grab("url", lambda: getattr(page, "url", "") or "")

    def _cookies() -> str:
        ctx = getattr(page, "context", None)
        if ctx is None:
            return "<no context>"
        return ",".join(sorted(c.get("name", "") for c in ctx.cookies()))

    _grab("cookies", _cookies)

    # 个人主页正文就有 1000+ 字，登录/验证弹层在文档尾部——1200 字截断会
    # 把真正的提示丢掉（2026-12-08 NAS 日志就是这样误判成 unknown）。提到
    # 3500 字，并在末尾附命中词，日志一眼看清是不是弹了验证墙。
    def _body() -> str:
        text = _visible_text(page, 3500)
        hit = [h for h in LOGIN_TEXTS if h in text]
        return (text or "<empty>") + (f" [LOGIN_HIT={hit}]" if hit else "")

    parts.append("body=" + _body())

    def _frames() -> str:
        frames = getattr(page, "frames", None) or []
        return " | ".join(f.url for f in frames[1:6]) or "<no iframe>"

    _grab("iframes", _frames)

    def _pages() -> str:
        ctx = getattr(page, "context", None)
        if ctx is None:
            return "<no context>"
        pages = getattr(ctx, "pages", None) or []
        return f"n={len(pages)} | " + " | ".join((getattr(pg, "url", "") or "")[:100] for pg in pages[:6])

    _grab("pages", _pages)

    def _node_count(sel: str) -> str:
        loc = page.locator(sel)
        n = loc.count()
        vis = sum(1 for i in range(min(n, 5)) if loc.nth(i).is_visible())
        return f"count={n},visible={vis}"

    # 入口候选逐个取证：一眼看出是老选择器过时还是新入口也没出
    for i, sel in enumerate(IM_ENTRY_CANDIDATES):
        _grab(f"entry{i}", lambda sel=sel: _node_count(sel))
    for label, sel in (("dialog", IM_DIALOG), ("conv", CONV_ITEM)):
        _grab(label, lambda sel=sel: _node_count(sel))

    # 页面上所有 im/msg/conv/dialog 相关的 data-e2e —— 浮层若换了结构，
    # 这里能直接看到新 e2e 名（本地探针就是靠这条看清 im-entry 内层是
    # something-button）。下次 NAS 再失败，不用再猜浮层用的是哪套属性。
    def _all_e2e() -> str:
        js = ("() => [...new Set([...document.querySelectorAll('[data-e2e]')]"
              ".map(e => e.getAttribute('data-e2e')))]"
              ".filter(x => /im|msg|message|conv|dialog|something/i.test(x||'')).slice(0,40)")
        val = page.evaluate(js)
        return ",".join(val) if val else "<none>"

    _grab("e2e", _all_e2e)

    msg = "; ".join(parts)
    log.warning("私信现场取证 %s", msg)
    return msg


# --------------------------------------------------------------- 登录
def detect_login(page) -> LoginState:
    """判断是否已登录。以"会话列表里有项"为准。

    不能只看 [data-e2e="im-dialog"] 是否存在：浮层节点在未登录/未加载时也在 DOM 里，
    拿它当标志会误判成已登录，后面所有会话查询都拿不到数据。
    """
    try:
        rows = page.locator(CONV_ITEM)
        total = rows.count()
        for i in range(min(total, 5)):
            # 浮层关闭时 DOM 里仍有会话节点（缓存），必须判可见性
            if rows.nth(i).is_visible():
                return LoginState("logged_in", f"会话列表可见（{total} 项）")
    except Exception:  # noqa: BLE001
        pass

    # 登录墙/验证弹层常在文档尾部（个人主页正文很长），800 字读不到——
    # 本地探针实测验证文案在第 1200 字之后。提到 3000 字再匹配。
    text = _visible_text(page, 3000)
    for hint in LOGIN_TEXTS:
        if hint in text:
            return LoginState("need_login", f"页面提示「{hint}」，请重新登录或完成验证")
    return LoginState("unknown", "既没看到会话列表，也没看到登录提示")


def block_resources(page, *, images: bool = False, third_party_docs: bool = False) -> None:
    """屏蔽视频/音频/字体（可选：图片、第三方 iframe 文档）资源请求。

    实测坑（2026-12-03）：NAS 上 Xvfb 软件渲染，首页视频信息流会把
    Chromium 渲染进程拖到假死——page.goto 之后所有协议调用全部挂起，
    请求永远不返回。会话列表/私信只需要文字和头像，视频一律掐掉。

    images=True 用于抓取场景：抖音首页封面图请求量极大，拦掉能明显
    降低渲染内存。只 abort 网络请求，`img.src` 属性仍然可读，所以火花图标
    （靠 src 里是否含 gray 判断熄灭）的识别不受影响。
    **发送原生表情必须放行图片**（表情面板缩略图是网络图片，拦掉后面板
    全是裂图、点击无效）——douyin_worker 按消息类型传 block_images=False。
    登录页也传 True（2026-12-07 起）：二维码是 data: URL 内嵌，不走网络，
    实测全拦后码照常出现可扫；旧注释"登录页必须拦图片会拦掉二维码"是错的。

    third_party_docs=True 会拦掉非抖音域的 iframe 文档：实测首页会挂一个
    第三方渲染进程（约 160MB），抓取私信完全用不到它。登录页不要开，
    验证码之类的第三方组件可能就在 iframe 里。

    font 一律拦：容器自带中文字体，昵称靠 DOM 文本读取，不依赖网页字体。
    """
    def _abort(route):
        try:
            rt = route.request.resource_type
            url = route.request.url
            if rt in ("media", "video", "audio"):
                route.abort()
            elif rt == "image" and images:
                route.abort()
            elif rt == "font":
                route.abort()
            elif rt == "document" and third_party_docs and not _is_douyin_host(url):
                route.abort()
            else:
                route.continue_()
        except Exception:  # noqa: BLE001
            try:
                route.continue_()
            except Exception:  # noqa: BLE001
                pass

    try:
        page.route("**/*", _abort)
    except Exception:  # noqa: BLE001
        log.debug("注册资源拦截失败（可能已注册）")


# 放行的域名：抖音主站及其静态资源/接口。第三方 iframe 一律拦。
_ALLOWED_HOSTS = (
    "douyin.com", "bytedance.com", "byteimg.com",
    "douyinpic.com", "zjcdn.com", "snssdk.com",
)


def _is_douyin_host(url: str) -> bool:
    try:
        host = url.split("//", 1)[1].split("/", 1)[0].split(":", 1)[0].lower()
    except Exception:  # noqa: BLE001
        return False
    return any(host == h or host.endswith("." + h) for h in _ALLOWED_HOSTS)


def block_media(page) -> None:
    """登录页专用：拦视频/音频/字体/**图片**。

    2026-12-07 实测（scripts/probe_qr_entry2.py 有头对照）：二维码是
    data: URL（base64 内嵌），不走网络图片请求——图片全拦后码照常出现、
    512x512 完整可扫。而登录弹层背后的首页信息流一张码用不上的封面图
    都要加载（实测 72 张），慢机上纯拖渲染。所以登录页图片一律拦。
    """
    block_resources(page, images=True)


# 旧名保留：open_im 等处仍按私有名调用
_block_heavy_media = block_media


def open_im(page, *, wait_ms: int = OPEN_IM_WAIT_MS, block_images: bool | None = None) -> LoginState:
    """打开会话列表。返回登录状态。

    入口链（2026-12-16 起，/chat 直达为首选）：
    0. 首选 CHAT_URL（/chat 整页 IM）——登录态下会话列表就是页面本体，
       不用找私信入口、不用点击浮层，慢机上省掉入口渲染 8~60 秒的波动
       （2026-12-16 NAS 实测：渲染基准 6.9~8.7 秒出 12 项会话）。进来后
       每 2 秒 detect 一拍、上限 CHAT_POLL_ROUNDS 拍（20 秒），命中即返回；
       报 logged_in/need_login 都直接返回，全部 unknown（渲染慢/页面改版）
       才降级到下面的轻入口链，最坏只多一次导航。
    1. LOGIN_URL（user/self）——轻页面，登录态下顶栏挂着私信入口
       [data-e2e="im-entry"]，找到后点击开浮层。
    2. 轻入口 40 秒（20 轮）没渲染出私信入口 → 回退推荐首页 HOME_URL
       （旧行为保底，最坏只比以前多一次轻页面导航，不会更差）。
       轮询预算与首页同档：2026-12-07 NAS 日志实锤 8 轮（16 秒）不够——
       23:04:10 进 user/self、23:04:48 就判"没渲染"回退了。
    3. 首页仍 unknown → 重载首页再试一次（原自愈逻辑）。

    unknown（既没会话列表也没登录提示）多为抖音页面偶发没渲染出来；
    need_login 是明确的未登录，任何一级命中都直接返回，不浪费时间回退。

    block_images 默认跟随 SPARKFLOW_BLOCK_IMAGES（默认开）：抓会话/读火花
    只需要文字，封面图不加载能省一大截内存。登录页不走这里。
    """
    if block_images is None:
        block_images = os.getenv("SPARKFLOW_BLOCK_IMAGES", "1").strip().lower() \
            not in ("0", "false", "no", "off")

    # 登录态预检（2026-12-08）：profile 里没有 sessionid/sessionid_ss/sid_tt，
    # 就不是"渲染慢"，是压根没登录。旧代码这时会空等 3×（6 秒+40 秒）≈2 分钟，
    # 最后报一句含糊的 unknown——用户以为程序卡了，其实是该重新扫码。
    # cookie 直接读自 context，不依赖页面渲染，毫秒级；读不到（测试假页面）
    # 返回 None，走原来的页面判定，行为不变。
    cookie = _has_login_cookie(page)
    if cookie is False:
        log.warning("profile 无登录 cookie，直接判未登录（免空等入口轮询）")
        return LoginState("need_login", "profile 里没有登录 cookie，请重新扫码")

    def _attempt(url: str, entry_rounds: int) -> LoginState:
        log.info("打开抖音页面 %s", url)
        # third_party_docs 从 True 改回 False（2026-12-08）：登录弹层/
        # 安全验证组件可能在非抖音域的 iframe 里，拦掉后页面既没有会话列表
        # 也没有登录提示，detect_login 只能报 unknown——正是 NAS 日志的症状。
        # 首页多出来的第三方渲染进程靠 video/media 拦截 + 单渲染进程限制兜底，
        # 不靠这条误伤范围极大的 document 拦截。
        block_resources(page, images=block_images, third_party_docs=False)
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(6000)

        if detect_login(page).state == "logged_in":
            return LoginState("logged_in", "已直接显示会话列表")

        # 入口渲染要 8 秒以上（实测 6 秒时还没有，8 秒时在），轮询等它出现。
        # 慢机（2026-12-07 实测另一台飞牛：首点 60+ 秒）20 秒经常出不来，
        # 首页轮询放宽到 40 秒；仍等不到也不能判"未登录"，见下方兜底。
        entry = None
        for _ in range(entry_rounds):
            try:
                entry = _find_im_entry(page)
            except Exception:  # noqa: BLE001
                entry = None
            if entry is not None:
                break
            page.wait_for_timeout(2000)
        if entry is None:
            # 找不到私信入口 ≠ 未登录：慢机上渲染超时很常见，直接报 need_login
            # 会让上层放弃本轮（不重试），用户看到的就是"时好时坏"。
            # 回到 detect_login 用页面文案定性：真未登录会命中 LOGIN_TEXTS；
            # 什么都没看到就报 unknown，让外层回退下一个入口/重载自愈。
            state = detect_login(page)
            if state.state == "logged_in":
                return state
            if state.state == "need_login":
                return LoginState("need_login", state.detail)
            # 留现场：到底重定向到哪、有没有登录组件被拦，日志一次说清
            _im_scene(page, f"no-entry:{entry_rounds * 2}s:{url}")
            landed = getattr(page, "url", None) or url
            return LoginState("unknown", f"私信入口 {entry_rounds * 2} 秒未渲染（{landed}）")
        try:
            # 2026-12-11 探针 v16-v26 定案：开浮层必须用 page.evaluate 内联
            # JS click。用 Playwright locator 链开浮层（locator.click 可信
            # 点击 / locator.evaluate）会杀死后续可信输入——点击通道归零
            # （v26 G1 locator 后 click delta=0、v25 R4 同；v16-v21 全灭），
            # page.evaluate 内联开浮层 4/4 存活（v23 P3 / v25 R2 / v26 G2
            # / v18 A-js），导航次数无关（v26 G2 nav2 全活），v7/v9b 成功
            # 路径即 page.evaluate。文字消息不依赖可信输入（execCommand
            # 插入），不受影响。
            # v32 补充（推翻 v8）：send_sticker 原以为必须可信点击（"合成
            # 点击到不了发送逻辑"是 v8 打错元素的错误结论）——实际处理器
            # 在表情项子元素 imgBox 且不查 isTrusted，合成派发即可发送
            # （v32d D1）。故表情链路不再依赖 CDP 输入通道，本内联开浮层
            # 与 v32 强显兜底构成全合成链。
            clicked = page.evaluate(
                """(sels) => {
                  for (const sel of sels) {
                    let nodes = [];
                    try {
                      if (sel.startsWith('xpath=')) {
                        const r = document.evaluate(
                          sel.slice(6), document, null,
                          XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
                        for (let i = 0; i < r.snapshotLength; i++) {
                          nodes.push(r.snapshotItem(i));
                        }
                      } else {
                        nodes = [...document.querySelectorAll(sel)];
                      }
                    } catch (e) { continue; }
                    for (const n of nodes) {
                      const st = getComputedStyle(n);
                      const r2 = n.getBoundingClientRect();
                      if (st.display !== 'none' && st.visibility !== 'hidden'
                          && r2.width > 0) {
                        n.click();
                        return true;
                      }
                    }
                  }
                  return false;
                }""", list(IM_ENTRY_CANDIDATES))
            if not clicked:
                raise RuntimeError("im-entry 未找到可见候选")
        except Exception as exc:  # noqa: BLE001
            # 内联点击失败退 locator 可信点击——走到这里大概率后续可信
            # 输入已被屏蔽，但旧行为总比打不开浮层强。
            log.warning("私信入口内联 JS 点击失败（%s），改用可信点击",
                        type(exc).__name__)
            try:
                entry.click(timeout=8000)
            except Exception as exc:  # noqa: BLE001
                # 偶发：页面还在渲染时入口元素已在 DOM 里但点不动（TimeoutError）。
                # 这**不代表未登录**——直接报 need_login 会让上层放弃本轮，
                # 用户看到的就是"明明登录了却抓不到好友"。这里退到坐标点击再试一次。
                log.warning("私信入口常规点击失败（%s），改用坐标点击", type(exc).__name__)
                try:
                    box = entry.bounding_box()
                    if box:
                        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    else:
                        return LoginState("unknown", f"私信入口不可点：{type(exc).__name__}")
                except Exception as exc2:  # noqa: BLE001
                    return LoginState("unknown", f"点私信入口失败：{type(exc2).__name__}")

        # v32 强显兜底（幂等）：内联点击激活模块后，会话列表浮层可能仍被
        # 祖先链上 display:none/visibility:hidden/width===0 的节点藏着
        # ——15:54 失败现场即此形态（入口点开但浮层不可见）。纯样式修正、
        # 不碰输入通道，每次 open_im 无条件跑一遍。尽力而为：evaluate
        # 抛异常（导航竞态等）也不许杀掉 open 流程，后面照常 detect_login。
        try:
            page.evaluate(_FORCE_IM_DIALOG_JS)
        except Exception as exc:  # noqa: BLE001
            log.debug("私信浮层强显兜底失败（不影响主流程）：%s", type(exc).__name__)

        page.wait_for_timeout(wait_ms)
        state = detect_login(page)
        if state.state != "logged_in":
            # 会话列表有时要等接口回来才渲染
            page.wait_for_timeout(5000)
            state = detect_login(page)
        if state.state != "logged_in":
            # 关键分支（2026-12-08 日志里 detail="既没看到会话列表，也没看到
            # 登录提示"就是这里）：入口点开了却没会话。留现场取证，区分
            # "登录组件被拦/页面重定向"和"接口慢"，不再只丢一句空话。
            _im_scene(page, f"clicked-no-conv:{url}")
        return state

    # 一级：/chat 整页 IM 直达（2026-12-16 探针 v11 实测）。登录态下会话
    # 列表就是页面本体，不用找 im-entry、不用点浮层——绕开慢机上入口渲染
    # 8~60 秒的波动。每 2 秒一拍轮询（CHAT_POLL_ROUNDS 拍 = 20 秒上限），
    # 命中即返回；这级是加速器不是主链，渲染慢直接降级老链路，不空转 40 秒。
    # 首轮生产固定 6+5 秒两拍贴着实测基准（6.9~8.7 秒）上限，波动超时即
    # miss——2026-12-16 17:28 日志实锤，故改轮询。
    # logged_in/need_login 都是明确结论直接返回；unknown 才继续下一拍。
    try:
        log.info("打开抖音页面 %s（/chat 直达）", CHAT_URL)
        block_resources(page, images=block_images, third_party_docs=False)
        page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=45000)
        state = LoginState("unknown", "/chat 尚未轮询")
        for _ in range(CHAT_POLL_ROUNDS):
            page.wait_for_timeout(2000)
            state = detect_login(page)
            if state.state == "logged_in":
                log.info("/chat 直达命中会话列表（%s）", state.detail)
                return state
            if state.state == "need_login":
                return state
        # 拍数耗尽仍 unknown：留现场取证再降级（entry/conv 计数、页面文字、
        # iframe 一次打进日志），下次定位不用再猜页面渲染成了什么样
        try:
            _im_scene(page, "chat-no-conv")
        except Exception:  # noqa: BLE001
            pass  # 取证是尽力而为，绝不挡降级
        log.info("/chat 未出会话（%s），降级轻入口链", state.detail)
    except Exception as exc:  # noqa: BLE001
        # 导航超时/页面改版都算这级失败，老链路原样保底，不会更差
        log.warning("/chat 直达失败（%s），降级轻入口链", type(exc).__name__)

    # 轻入口给 20 轮（约 40 秒 + 6 秒首等），与首页同预算：登录态个人主页
    # 顶栏入口渲染理论上比推荐首页快，但 2026-12-07 NAS 实测 8 轮（16 秒）
    # 就被判死回退——慢机上轻页面也要 40 秒级。给少了每轮都白加载最重的
    # 信息流，轻入口等于白引入。
    state = _attempt(LOGIN_URL, entry_rounds=20)
    # 会话列表没渲染 ≠ 入口没渲染：只有"入口没渲染"才值得回退首页换页面，
    # "点了入口没会话"回退也只会重演一遍，白扔一轮 40 秒（2026-12-08 结论）。
    # detail 以"私信入口"开头 = 入口缺失；其余（含"既没看到会话列表…"）=
    # 入口点开了但会话没出，这类只重载轻入口，不碰信息流最重的首页。
    entry_missing = state.state == "unknown" and state.detail.startswith("私信入口")
    if entry_missing:
        log.info("轻入口 user/self 没渲染出私信入口（%s），回退推荐首页 %s",
                 state.detail, HOME_URL)
        state = _attempt(HOME_URL, entry_rounds=20)
    elif state.state == "unknown":
        log.info("轻入口私信浮层未出会话（%s），重载轻入口重试一次", state.detail)
        state = _attempt(LOGIN_URL, entry_rounds=20)

    if state.state == "unknown":
        # 偶发页面没渲染；同样按入口是否缺失决定重载哪个页面，不再无条件回首页
        if entry_missing:
            log.warning("私信浮层识别为 unknown，重载首页重试一次")
            state = _attempt(HOME_URL, entry_rounds=20)
        else:
            log.warning("私信浮层未出会话，重载轻入口重试一次")
            state = _attempt(LOGIN_URL, entry_rounds=20)
    log.info("私信浮层状态：%s %s", state.state, state.detail)
    return state


# --------------------------------------------------------------- 会话与火花
def _row_name(row) -> str:
    """读取会话项昵称。

    会话项结构里 title 与 streak、时间在同一个 wrapper 内，
    直接用 [class*="Itemtitle"] 会连带把天数、时间读进来，
    所以优先取 class 精确叫 conversationConversationItemtitle 的节点。
    """
    try:
        exact = row.locator('[class*="Itemtitle"]')
        for i in range(min(exact.count(), 4)):
            node = exact.nth(i)
            cls = (node.get_attribute("class") or "")
            if "Wrapper" in cls:
                continue
            text = (node.inner_text(timeout=1200) or "").strip()
            if text:
                return text.split("\n")[0].strip()
        # 兜底：wrapper 的第一行
        if exact.count():
            return (exact.first.inner_text(timeout=1200) or "").split("\n")[0].strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _row_streak(row) -> Streak:
    """读取会话项里的火花：图标文件名判点亮，文字取天数。"""
    try:
        info = row.evaluate(
            """el => {
            const box = el.querySelector('[class*="streakContainer"]');
            if (!box) return null;
            const img = box.querySelector('img');
            const txt = box.querySelector('[class*="normalText"]') || box;
            return {
                src: img ? (img.getAttribute('src') || '') : '',
                text: (txt.innerText || '').trim(),
                color: txt ? (getComputedStyle(txt).color || '') : '',
            };
        }"""
        )
    except Exception:  # noqa: BLE001
        return Streak()

    if not info:
        return Streak()

    digits = re.sub(r"[^0-9]", "", info.get("text") or "")
    days = int(digits) if digits else 0
    src = (info.get("src") or "").lower()
    # gray_normal.png = 已熄灭；normal_normal.png = 点亮
    lit = bool(src) and "gray" not in src
    return Streak(days=days, lit=lit)


def list_conversations(page) -> list[dict]:
    """当前可见的会话列表：[{index, name, streak}]。"""
    rows = page.locator(CONV_ITEM)
    total = rows.count()
    out = []
    for i in range(total):
        row = rows.nth(i)
        try:
            if not row.is_visible():
                continue
        except Exception:  # noqa: BLE001
            continue
        out.append({"index": i, "name": _row_name(row), "streak": _row_streak(row)})
    return out


# 从会话项向上找真正可滚动的祖先容器，用 JS 直接改 scrollTop。
# 抖音私信浮层是虚拟列表：DOM 里始终只有首屏十几项，靠容器滚动替换内容。
# 旧版用 mouse.wheel + first.bounding_box() 定位鼠标落点，实测同一列表
# 有时滚到 18 项、有时只有 10 项（鼠标没落在滚动容器上就纹丝不动），
# 概率性漏掉列表深处的好友。JS 直接操作滚动容器不依赖鼠标坐标，稳定得多。
_SCROLL_CONTAINER_JS = """(sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    let node = el.parentElement;
    while (node) {
        const st = getComputedStyle(node);
        const canScroll = /(auto|scroll)/.test(st.overflowY)
            && node.scrollHeight > node.clientHeight + 4;
        if (canScroll) return node;
        node = node.parentElement;
    }
    return null;
}"""


def _scroll_conversations(page, step: int = 400) -> bool:
    """把会话列表向下滚动一屏。返回是否真的滚动了。"""
    try:
        moved = page.evaluate(
            """([sel, step]) => {
                const find = %s;
                const c = find(sel);
                if (!c) return -1;
                const before = c.scrollTop;
                c.scrollTop = before + step;
                return c.scrollTop - before;
            }""" % _SCROLL_CONTAINER_JS,
            [CONV_ITEM, step],
        )
        if moved and moved > 0:
            return True
    except Exception:  # noqa: BLE001
        pass
    # 兜底：JS 找不到容器时退回滚轮（鼠标落在第一个会话项上）
    try:
        box = page.locator(CONV_ITEM).first.bounding_box()
        if not box:
            return False
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.wheel(0, step)
        return True
    except Exception:  # noqa: BLE001
        return False


def collect_all_conversations(page, *, max_scrolls: int = 15, rounds: int = 3) -> list[dict]:
    """滚动会话列表抓全量好友（去重，按昵称）。

    首屏只渲染十几项，往下滑才有更多；连续两轮滚动没有新增即认为到底。
    """
    seen: dict[str, dict] = {}
    last_new = -1
    stable = 0
    for round_no in range(max_scrolls):
        for item in list_conversations(page):
            name = (item.get("name") or "").strip()
            if name and name not in seen:
                seen[name] = item
        if len(seen) == last_new:
            stable += 1
            if stable >= 3:
                break
        else:
            stable = 0
            last_new = len(seen)
        if not _scroll_conversations(page, 400):
            break
        page.wait_for_timeout(900)
    return list(seen.values())


def find_conversation(page, friend_name: str, *, max_scrolls: int = 15):
    """按昵称匹配会话项，返回 (locator, 实际昵称) 或 (None, 原因)。

    先精确匹配；精确匹配失败时，若整个列表里恰好只有一个昵称**包含**
    目标名的会话，也用它（手动添加好友常少写装饰符号，如「丶示例」写成
    「示例」）。包含匹配命中多个时宁可漏发也不发错人，把候选列出来。

    会话列表是虚拟渲染：DOM 里始终只有首屏十几项，滚动时内容被替换。
    必须像 collect_all_conversations 那样滚动 + 累积去重 + 稳定判定，
    才能覆盖全量好友。2026-12-04 飞牛现场：火花抓取能拿到 18 项，
    旧版查找只等 800ms / 10 轮就停，第 14 位的「丶示例」被漏掉。
    """
    want = _norm(friend_name)
    fuzzy: list[tuple[object, str]] = []
    seen: set[str] = set()
    last_new = -1
    stable = 0
    for attempt in range(max_scrolls):
        rows = page.locator(CONV_ITEM)
        count = rows.count()
        for i in range(count):
            row = rows.nth(i)
            try:
                if not row.is_visible():
                    continue
            except Exception:  # noqa: BLE001
                continue
            name = _row_name(row)
            if not name:
                continue
            seen.add(name)
            if _norm(name) == want:
                return row, name
            if want and want in _norm(name) and not _seen(fuzzy, name):
                fuzzy.append((row, name))

        # 与 collect_all_conversations 相同的稳定判定：连续两轮无新增即到底
        if len(seen) == last_new:
            stable += 1
            if stable >= 3:
                break
        else:
            stable = 0
            last_new = len(seen)
        log.info(
            "第 %d 轮未找到「%s」（可见 %d 项，累计 %d 项）",
            attempt + 1, friend_name, count, len(seen),
        )
        if not _scroll_conversations(page, 400):
            break
        page.wait_for_timeout(900)
    if len(fuzzy) == 1:
        row, name = fuzzy[0]
        log.info("精确匹配失败，「%s」唯一命中包含匹配「%s」，按它发送", friend_name, name)
        return row, name
    if fuzzy:
        names = "、".join(n for _, n in fuzzy[:6])
        return None, (
            f"昵称「{friend_name}」精确匹配失败，包含它的会话有 {len(fuzzy)} 个（{names}），"
            "为避免发错人不发送；请把好友昵称改成列表里的完整名字"
        )
    if looks_degraded(seen):
        # 改判：列表本身就不对（太少/数字 ID），不是昵称写错——
        # 把真正的动作（重新扫码登录）告诉用户，别让他去改昵称。
        reason = (
            f"登录态疑似降级：会话列表只读到 {len(seen)} 项"
            f"（判定线 {DEGRADED_CONVERSATION_MIN} 项），登录态可能被抖音降级，"
            "请到 WebUI 账号区重新扫码登录"
        )
        log.error("%s", reason)
        return None, reason
    return None, f"会话列表里找不到昵称完全匹配「{friend_name}」的会话"


def _seen(fuzzy: list, name: str) -> bool:
    return any(n == name for _, n in fuzzy)


def read_streak(page, friend_name: str) -> Streak | None:
    """读指定好友当前的火花状态；找不到会话返回 None。"""
    row, _ = find_conversation(page, friend_name, max_scrolls=6)
    if row is None:
        return None
    return _row_streak(row)


# --------------------------------------------------------------- 发送
def _chat_title(page) -> str:
    """聊天窗口标题里的对方昵称。

    昵称在 StackLayoutStackChatHeadertitle，不在 StackLayoutStackTitleBar 里
    ——后者只有「消息（N）」这个列表标题，取错会把自己吓一跳。

    /chat 整页 IM（2026-12-16 探针 v11）没有 im-dialog，标题在
    RightPanelHeadertitle（实测 innerText 首行=好友昵称「丶许诺」）。
    两处都取不到返回 ''，调用方（send_message/send_sticker）按
    `if title and ...` 跳过校验——取不到昵称不拦发送，只失去发错人保护。
    """
    try:
        return page.evaluate(
            """() => {
            const firstLine = (n) => (n.innerText || '').trim().split('\\n')[0] || '';
            const dlg = document.querySelector('[data-e2e="im-dialog"]');
            if (dlg) {
                const nodes = [...dlg.querySelectorAll('[class*="ChatHeader"][class*="title"]')];
                for (const n of nodes.reverse()) {   // 由内向外，取最里层
                    const t = firstLine(n);
                    if (t) return t;
                }
            }
            // /chat 整页 IM：RightPanelHeadertitle（可能命中 titleContainer
            // 等多个同前缀节点，取第一个有文本的）
            const alts = [...document.querySelectorAll(
                '[class*="RightPanelHeader"][class*="title"]')];
            for (const n of alts) {
                const t = firstLine(n);
                if (t) return t;
            }
            return '';
        }"""
        )
    except Exception:  # noqa: BLE001
        return ""


def _bubbles(page, *, limit: int = 12) -> list[dict]:
    """最近的气泡，**最新的在前**。

    消息列表在 DOM 里是倒序的：索引 0 是最新一条。取末尾 N 个等于拿最旧的消息，
    回读会永远看不到刚发出去的那条。
    归属判定用类名里是否包含 isFromMe——它前面接的是 MessageBoxContent，
    不是词边界，用正则 (^|\\s)isFromMe 匹配不到。

    返回字段：text/fromMe/failed 之外还有——
      pending：祖先类名带 spinner/isSending（发送中，不能当成功）
      imgs：气泡内 img 元素个数（原生表情气泡没有文字，只能按图识别）
      src：气泡里第一张图的 src 属性（资源拦截只掐网络，属性仍可读）
    """
    try:
        return page.evaluate(
            """(limit) => {
            const items = [...document.querySelectorAll('[data-e2e="msg-item-content"]')];
            return items.slice(0, limit).map(el => {
                let a = el, fromMe = false, failed = false, pending = false;
                for (let k = 0; k < 7 && a; k++) {
                    const c = (a.className || '').toString();
                    if (c.includes('isFromMe')) fromMe = true;
                    if (/fail|error|resend/i.test(c)) failed = true;
                    if (/spin|isSending/i.test(c)) pending = true;
                    a = a.parentElement;
                }
                const img = el.querySelector('img');
                return {
                    text: (el.innerText || '').trim().slice(0, 80),
                    fromMe, failed, pending,
                    imgs: el.querySelectorAll('img').length,
                    src: img ? (img.getAttribute('src') || '') : '',
                };
            });
        }""",
            limit,
        )
    except Exception as exc:  # noqa: BLE001
        # 静默吞掉会让回读失败表现成「16 秒没气泡」，定性时查无对证
        log.warning("_bubbles 读取失败：%s：%s", type(exc).__name__, exc)
        return []


def _count_sent(page, text: str) -> int:
    """最近气泡里，自己发出的、文本匹配的条数。用于发送前后的增量对比。"""
    probe = _norm(text)
    if not probe:
        return 0
    return sum(
        1 for it in _bubbles(page, limit=15)
        if it["fromMe"] and probe in _norm(it["text"])
    )


# 顶部元素身份标记 / 判定（2026-12-17 no-echo 三连诊）：计数式回读
# （前 N 条里 fromMe+含图的数量）在消息列表封顶时会漏判——新贴纸挤进
# 0 号位、最旧那条（续火花好友往往也是火焰）同时挤出窗口，数量不增、
# `len(hits) > before` 永远不成立，而截图里贴纸早已发出。元素引用存
# window 跨 evaluate 有效：顶部换新、且新顶部是自己发的含图气泡才算回显。
_TOP_MARK_JS = """() => {
    const items = document.querySelectorAll('[data-e2e="msg-item-content"]');
    window.__spkBaseTop = items[0] || null;
}"""

_TOP_NEW_JS = """() => {
    const items = document.querySelectorAll('[data-e2e="msg-item-content"]');
    const top = items[0] || null;
    if (!top || top === window.__spkBaseTop) return {changed: false};
    let a = top, fromMe = false;
    for (let k = 0; k < 7 && a; k++) {
        if (((a.className || '').toString()).includes('isFromMe')) fromMe = true;
        a = a.parentElement;
    }
    return {changed: true, fromMe: fromMe,
            imgs: top.querySelectorAll('img').length};
}"""


def _top_new_from_me_img(page) -> bool:
    """列表顶部是否已换成「自己新发出的含图气泡」。

    计数式回读的补充判据（背景见 _TOP_MARK_JS 注释）。基线在合成点击前
    打标，之后才可能有新节点插入 0 号位：对方来消息不算（fromMe 拦掉），
    节点原地重渲染不算（身份没变）。
    """
    try:
        r = page.evaluate(_TOP_NEW_JS)
    except Exception:  # noqa: BLE001
        return False
    return bool(isinstance(r, dict) and r.get("changed")
                and r.get("fromMe") and (r.get("imgs") or 0) > 0)


# 输入框候选：主选择器失效时逐个尝试（抖音改版时 data-e2e 可能变）
INPUT_SELECTORS = (
    '[data-e2e="msg-input"] [contenteditable="true"]',
    '[data-e2e="msg-input"]',
    '[data-e2e="im-dialog"] [contenteditable="true"]',
)

# 表情按钮 / 表情面板候选：抖音压缩类名随版本变，按特征列多候选逐个试
# （思路参考 douyin-auto-fire，选择器自行整理不照抄——它的类名同样会被抖音改掉）
# 2026-12-16 分两段：前段 im-dialog 前缀服务私信浮层（老链路）；后段
# /chat 整页 IM 候选（探针 v11 实测）——/chat 没有 im-dialog 容器，按钮
# svg.messageMsgInputiconAction 挂在 [data-e2e="msg-input"] 内（祖先链
# msg-input > inputColumn > inputRow > inputAction > svg），面板
# componentsemojiemojiPanel 挂在 semi-modal-body 下、点开前 DOM 零副本。
STICKER_BUTTONS = (
    '[data-e2e="im-dialog"] [class*="MsgInput"][class*="iconAction"]',
    '[data-e2e="im-dialog"] button[aria-label*="表情"]',
    '[data-e2e="im-dialog"] [role="button"][aria-label*="表情"]',
    '[data-e2e="im-dialog"] [title*="表情"]',
    '[data-e2e="im-dialog"] [class*="emoji"][class*="Action"]',
    # /chat 整页 IM（按钮在 msg-input 内，作用域天然限死不会点错）
    '[data-e2e="msg-input"] [class*="MsgInput"][class*="iconAction"]',
    '[data-e2e="msg-input"] [class*="emoji"][class*="Action"]',
)
STICKER_PANELS = (
    '[data-e2e="im-dialog"] [class*="emojiPanel"]',
    '[data-e2e="im-dialog"] [class*="EmojiPanel"]',
    '[data-e2e="im-dialog"] [class*="emoji"][class*="Panel"]',
    '[data-e2e="im-dialog"] [class*="stickerPanel"]',
    '[data-e2e="im-dialog"] [class*="StickerPanel"]',
    # /chat 整页 IM：面板在 semi-modal portal 下（不在 msg-input 内）
    '.semi-modal [class*="emojiPanel"]',
)

# 发送按钮候选（2026-12-08 根因修复的兜底）：回车没送达输入框时改点
# 发送按钮。与表情按钮同理，抖音压缩类名随版本变，按特征列多候选逐个试。
# 现场依据：失败截图里红色发送键亮着、文字留在输入框——按钮存在且可点。
SEND_BUTTONS = (
    '[data-e2e="im-dialog"] [class*="MsgInput"][class*="send"]',
    '[data-e2e="im-dialog"] [class*="sendBtn"]',
    '[data-e2e="im-dialog"] [class*="SendBtn"]',
    '[data-e2e="im-dialog"] button[aria-label*="发送"]',
    '[data-e2e="im-dialog"] [role="button"][aria-label*="发送"]',
    '[data-e2e="im-dialog"] [title*="发送"]',
    '[data-e2e="msg-input"] [class*="send"]',
)

# Xvfb 容器里 Playwright 的真实鼠标事件会被页面吃掉（登录验证环节已实证），
# 发送链路全部改用 DOM 事件驱动，鼠标只作兜底。
_DOM_CLICK_JS = r"""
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

# contenteditable 不吃 value setter，用 execCommand 插入文本；
# 这是浏览器原生编辑指令，Draft.js / Slate 这类编辑器都能收到 input 事件。
_INSERT_TEXT_JS = r"""
(el, text) => {
  el.focus();
  const sel = window.getSelection();
  if (sel) {
    const range = document.createRange();
    range.selectNodeContents(el);
    range.collapse(false);
    sel.removeAllRanges();
    sel.addRange(range);
  }
  return document.execCommand('insertText', false, text);
}
"""

_DOM_ENTER_JS = r"""
(el) => {
  el.focus();
  const base = { bubbles: true, cancelable: true, view: window, key: 'Enter',
                 code: 'Enter', keyCode: 13, which: 13 };
  for (const Ctor of ['KeyboardEvent']) {
    for (const type of ['keydown', 'keypress', 'keyup']) {
      // 2026-12-11 v32 修复：Ctor 是字符串，new Ctor 一直 TypeError
      //（"Ctor is not a constructor"），被调用方 try/except 吞掉——
      // DOM 回车兜底从上线起从未真正派发过事件。必须 new window[Ctor]。
      el.dispatchEvent(new window[Ctor](type, base));
    }
  }
  return true;
}
"""

# 对打标表情项派发合成点击全序列（2026-12-11 探针 v32 定案的发送触发方式）。
# 发送处理器挂在表情项的 imgBox 子元素上（onClick → handleSendEmoji），
# 不检查 isTrusted，合成点击即可发送（v32d D1 实锤：POST message/send +
# 气泡回显）。两个坑：① 派发到外层项会被面板祖先的 onClick stopPropagation
# 吞掉（v8 的"合成到不了发送逻辑"实为点错元素）；② 打开私信模块后 CDP
# 可信输入通道晚间必死（v32c/d），locator.click 派发不出去。合成链
# 不依赖输入通道，昼夜一致。
_SYN_STICKER_CLICK_JS = r"""() => {
  const el = document.querySelector('[data-sp-sticker-target="1"]');
  if (!el) return 'no-target';
  const r = el.getBoundingClientRect();
  const base = {bubbles: true, cancelable: true, view: window,
                clientX: r.x + r.width / 2, clientY: r.y + r.height / 2,
                button: 0, buttons: 1, detail: 1};
  for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
    const C = type.indexOf('pointer') === 0 ? PointerEvent : MouseEvent;
    el.dispatchEvent(new C(type, Object.assign({pointerId: 1, isPrimary: true}, base)));
  }
  return 'dispatched';
}"""

# 强显私信浮层容器链（open_im 兜底，v32 定案）：晚间内联点击点得到入口
# 但 app 状态机拒绝打开浮层（conv 在 DOM、visible=0、祖先 KTRSIMc5
# display:none）。把 im-dialog 到 body 的隐藏祖先链翻成可见是幂等操作：
# 已打开时无可见改动，拒绝打开时直接点亮列表，detect_login 的
# is_visible 检查随之通过。纯样式操作、不碰输入通道（可信点击开浮层
# 会杀输入，v30/v31）。没有浮层时原样返回 false。
_FORCE_IM_DIALOG_JS = r"""() => {
  const dlg = document.querySelector('[data-e2e="im-dialog"]');
  if (!dlg) return false;
  let el = dlg;
  while (el && el.nodeType === 1) {
    const st = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    if (st.display === 'none' || st.visibility === 'hidden' || r.width === 0) {
      el.style.setProperty('display', 'block', 'important');
      el.style.setProperty('visibility', 'visible', 'important');
      if (r.width === 0) el.style.setProperty('width', 'auto', 'important');
    }
    if (el === document.body) break;
    el = el.parentElement;
  }
  return true;
}"""


def _find_input(page):
    """定位聊天输入框，返回 locator 或 None。"""
    for sel in INPUT_SELECTORS:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                return loc
        except Exception:  # noqa: BLE001
            continue
    return None


def _chat_opened(page) -> bool:
    """聊天窗是否真的打开了：输入框可见，或标题区出现内容。

    之前只靠 wait_for_timeout 硬等——点击没生效时白等 4.5 秒，
    然后在一个根本没打开的窗口里找输入框，报「找不到输入框」。
    """
    return _find_input(page) is not None or bool(_chat_title(page))


def _open_chat(page, row, name: str) -> bool:
    """打开会话并确认真的打开了。DOM 点击优先，鼠标兜底。"""
    try:
        row.evaluate(_DOM_CLICK_JS)
    except Exception as exc:  # noqa: BLE001
        log.info("DOM 点击会话行异常：%s", type(exc).__name__)
    deadline = time.time() + OPEN_CONV_WAIT_MS / 1000
    while time.time() < deadline:
        if _chat_opened(page):
            return True
        page.wait_for_timeout(500)
    # DOM 点击没让聊天窗打开（可能监听在列表容器的别的事件上），鼠标再试一次
    log.info("DOM 点击会话未打开聊天窗，改用鼠标点击兜底")
    try:
        row.click(timeout=4000)
    except Exception as exc:  # noqa: BLE001
        log.info("鼠标点击会话行失败：%s", type(exc).__name__)
        return False
    deadline = time.time() + OPEN_CONV_WAIT_MS / 1000
    while time.time() < deadline:
        if _chat_opened(page):
            return True
        page.wait_for_timeout(500)
    return False


def _title_matches(title: str, name: str, *, loose: bool = False) -> bool:
    """聊天窗标题与目标名是否一致。title 为空 = 取不到昵称，不拦（见 _chat_title）。

    loose（群聊目标）：群窗标题可能带成员数等后缀（如「技术来了三群 (42)」），
    严格相等会把发送拦死；放宽为双向包含——仍能挡住开错会话，只是容忍装饰差异。
    """
    if not title:
        return True
    t, n = _norm(title), _norm(name)
    if t == n:
        return True
    if loose and t and n:
        return n in t or t in n
    return False


def send_message(page, friend_name: str, text: str, *,
                 loose_title: bool = False) -> tuple[bool, str, str]:
    """给指定好友发一条消息。

    返回 (ok, evidence, detail)：
      evidence = page_echo（气泡回显）/ none
    抖音 IM 无 HTTP 发送接口，所以没有 server_confirmed 这一级。
    """
    row, name = find_conversation(page, friend_name)
    if row is None:
        return False, "none", name

    log.info("打开会话：%s", name)
    if not _open_chat(page, row, name):
        return False, "none", "点击会话后聊天窗没有打开"

    # 聊天窗刚点开时输入框组件尚未就绪，立刻写入+回车会被吞（2026-12-04 现场：
    # 开窗 1.1s 即回车，Enter 无效且无任何报错）。等窗口稳定再动手。
    page.wait_for_timeout(1500)

    title = _chat_title(page)
    if not _title_matches(title, name, loose=loose_title):
        return False, "none", f"聊天窗口对象不符：想要 {name}，实际 {title}"

    box = _find_input(page)
    if box is None:
        return False, "none", "聊天窗已打开但找不到输入框"

    before = _count_sent(page, text)
    typed_ok = False
    try:
        # 1) execCommand 原生插入（不依赖鼠标与键盘焦点链路）
        try:
            inserted = box.evaluate(_INSERT_TEXT_JS, text)
            page.wait_for_timeout(400)
            typed = (box.inner_text() or "").strip()
            typed_ok = bool(inserted) and _norm(text) in _norm(typed)
            if typed_ok:
                log.info("输入框已写入文本（execCommand）")
        except Exception as exc:  # noqa: BLE001
            log.info("execCommand 输入失败：%s", type(exc).__name__)
        # 2) 兜底：焦点 + 逐键输入
        if not typed_ok:
            box.evaluate("el => el.focus()")
            page.keyboard.type(text, delay=55)
            page.wait_for_timeout(500)
            typed = (box.inner_text() or "").strip()
            typed_ok = _norm(text) in _norm(typed)
            if typed_ok:
                log.info("输入框已写入文本（keyboard.type）")
        if not typed_ok:
            return False, "none", "输入框内容与预期不一致，已放弃发送"
    except Exception as exc:  # noqa: BLE001
        return False, "none", f"输入失败：{type(exc).__name__}"

    # --- 回车发送（2026-12-08 根因修复）---
    # 旧版直接 page.keyboard.press("Enter")，它发给"当前持焦元素"——焦点被
    # 会话里的视频卡片/新消息渲染抢走后，回车打到别处：输入框文字原地不动、
    # 无气泡、无报错（刘垒/E 两会话 3 次全灭的现场）。三道保险：
    #   1) box.press("Enter")：Playwright locator.press 会先把焦点拉回该
    #      元素再按键，从源头保证回车落进输入框；
    #   2) 回车后校验输入框清空，没清空 = 回车没送达 → 点发送按钮兜底；
    #   3) 失败截图时 _debug_shot 附带 activeElement 取证。
    probe = _norm(text)
    try:
        box.press("Enter")
        log.info("已回车发送（locator.press）")
    except Exception as exc:  # noqa: BLE001
        log.info("locator.press 回车失败：%s，改用 keyboard", type(exc).__name__)
        try:
            page.keyboard.press("Enter")
            log.info("已回车发送（keyboard）")
        except Exception as exc2:  # noqa: BLE001
            log.info("keyboard 回车失败：%s，改用 DOM 回车", type(exc2).__name__)
            try:
                box.evaluate(_DOM_ENTER_JS)
                log.info("已回车发送（dom）")
            except Exception as exc3:  # noqa: BLE001
                return False, "none", f"回车发送失败：{type(exc3).__name__}"

    # 校验输入框是否清空：没清空说明回车没送达，点发送按钮兜底。
    # 输入框文本是 contenteditable，清空后 inner_text 为空或不再含原文。
    page.wait_for_timeout(700)
    try:
        residue = _norm(box.inner_text() or "")
    except Exception:  # noqa: BLE001
        residue = probe  # 读不到就当没清空，走兜底
    if probe and probe in residue:
        log.info("回车后输入框未清空，改点发送按钮兜底")
        if _click_first_visible(page, SEND_BUTTONS):
            page.wait_for_timeout(700)
            try:
                residue = _norm(box.inner_text() or "")
            except Exception:  # noqa: BLE001
                residue = ""
        else:
            log.info("发送按钮兜底失败：候选选择器都没点到")
        if probe and probe in residue:
            # 两条路都没清空：不直接判死——气泡回读才是终审，但先记下来。
            log.info("发送按钮兜底后输入框仍有残留文本")

    # 回读：自己发出的这条文本出现了新的气泡、且无失败标记。
    # 不用气泡总数比较——DOM 只保留最近若干条，发前发后都取到上限，数量不会变。
    deadline = time.time() + SEND_WAIT_MS / 1000 + 4
    while time.time() < deadline:
        page.wait_for_timeout(600)
        items = _bubbles(page, limit=15)
        hits = [it for it in items if it["fromMe"] and probe and probe in _norm(it["text"])]
        if len(hits) > before:
            # hits[0] 是最新那条
            if hits and hits[0]["failed"]:
                _debug_shot(page, "marked-failed")
                return False, "none", f"消息已发出但页面标记失败（{name}）"
            return True, "page_echo", f"已发送给 {name}，页面已回显"

    _debug_shot(page, "no-echo")
    return False, "none", f"发送后 {SEND_WAIT_MS // 1000} 秒内未见气泡回显"


# ----------------------------------------------------------- 原生表情（sticker）
def _sticker_panel(page):
    """当前可见的表情面板 locator；没有返回 None。"""
    for sel in STICKER_PANELS:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                return loc
        except Exception:  # noqa: BLE001
            continue
    return None


def _click_first_visible(page, selectors: tuple[str, ...]) -> bool:
    """按候选选择器逐个 DOM 点击第一个可见元素；点到任意一个即返回 True。"""
    for sel in selectors:
        try:
            btns = page.locator(sel)
            target = None
            for i in range(min(btns.count(), 6)):
                b = btns.nth(i)
                if b.is_visible():
                    target = b
                    break
            if target is None:
                continue
            target.evaluate(_DOM_CLICK_JS)
            return True
        except Exception as exc:  # noqa: BLE001
            log.info("DOM 点击失败（%s）：%s", sel, type(exc).__name__)
            continue
    return False


def _open_sticker_panel(page, *, wait_ms: int = 3000) -> bool:
    """点表情按钮打开面板；面板已经开着就直接返回 True。"""
    if _sticker_panel(page) is not None:
        return True
    for sel in STICKER_BUTTONS:
        try:
            btns = page.locator(sel)
            target = None
            for i in range(min(btns.count(), 6)):
                b = btns.nth(i)
                if b.is_visible():
                    target = b
                    break
            if target is None:
                continue
            target.evaluate(_DOM_CLICK_JS)
        except Exception as exc:  # noqa: BLE001
            log.info("点表情按钮失败（%s）：%s", sel, type(exc).__name__)
            continue
        deadline = time.time() + wait_ms / 1000
        while time.time() < deadline:
            if _sticker_panel(page) is not None:
                return True
            page.wait_for_timeout(200)
    return False


def _sticker_thumbs(page) -> tuple[int, int]:
    """当前表情面板的缩略图加载情况 (loaded, total)；取不到面板返回 (0, 0)。"""
    panel = _sticker_panel(page)
    if panel is None:
        return 0, 0
    try:
        loaded, total = panel.evaluate(
            """el => {
                const imgs = [...el.querySelectorAll('img')];
                return [imgs.filter(i => i.complete && i.naturalWidth > 0).length,
                        imgs.length];
            }"""
        )
        return int(loaded), int(total)
    except Exception:  # noqa: BLE001
        return 0, 0


def _wait_sticker_thumbs(page, *, seconds: float = 8.0) -> tuple[int, int]:
    """等面板缩略图加载出第一张，超时返回最后采样。

    缩略图是网络图片：图片请求被拦截（SPARKFLOW_BLOCK_IMAGES 默认开）时
    面板全是裂图，点表情发不出去——2026-12-11 NAS 实锤（同日 7 连败、
    截图 send-debug-sticker-no-echo-*.jpg 里缩略图全裂）。发送链路已按
    消息类型放行图片（douyin_worker 传 block_images=False），这里只负责
    观测取证：加载了打 INFO，0 张打 warning，失败 detail 带统计。
    """
    deadline = time.time() + seconds
    loaded = total = 0
    while True:
        loaded, total = _sticker_thumbs(page)
        if loaded > 0 or time.time() >= deadline:
            break
        page.wait_for_timeout(500)
    return loaded, total


# 面板里按名字定位表情项并用 DOM 事件点击。一次 evaluate 完成定位+点击，
# 返回 dict（不带元素引用）：{clicked, reason?, how?, total?, avail?, src?}
# 匹配顺序：desc/aria-label/title/alt 精确 → 包含 → 滚动面板重找 → fallback 序号。
_LOCATE_STICKER_JS = r"""
([name, fallbackIndex]) => {
  // /chat 整页 IM 没有 im-dialog（面板挂在 .semi-modal portal 下）：容器判定
  // 放宽到「im-dialog 或 semi-modal 至少一个在」，查询根落到 document——每个
  // 候选选择器都自带作用域前缀，不会误命中别处同名元素（与 Python 侧
  // STICKER_PANELS 逐条对齐；2026-12-17 /chat 贴纸首跑实锤：thumbs 用
  // .semi-modal 候选 24/24 命中，这里却因 im-dialog 早退报 sticker-not-found）。
  const dlg = document.querySelector('[data-e2e="im-dialog"]');
  const semi = document.querySelector('.semi-modal');
  if (!dlg && !semi) return {clicked: false, reason: '私信浮层不在 DOM 里'};
  const panelSels = [
    '[data-e2e="im-dialog"] [class*="emojiPanel"]',
    '[data-e2e="im-dialog"] [class*="EmojiPanel"]',
    '[data-e2e="im-dialog"] [class*="emoji"][class*="Panel"]',
    '[data-e2e="im-dialog"] [class*="stickerPanel"]',
    '[data-e2e="im-dialog"] [class*="StickerPanel"]',
    '.semi-modal [class*="emojiPanel"]',
  ];
  let panel = null;
  for (const s of panelSels) {
    for (const p of document.querySelectorAll(s)) {
      const st = getComputedStyle(p);
      const r = p.getBoundingClientRect();
      if (st.display !== 'none' && st.visibility !== 'hidden' && r.height > 40) {
        panel = p;
        break;
      }
    }
    if (panel) break;
  }
  if (!panel) return {clicked: false, reason: '表情面板未打开'};

  // 项候选：类名带 emojiItem/stickerItem 的节点，只留最外层（desc 也含
  // "emojiItem" 子串，会把描述节点算进来）；一个都没有再退回 role=button/li
  const collect = () => {
    const raw = [...panel.querySelectorAll(
      '[class*="emojiItem"], [class*="stickerItem"], [class*="StickerItem"]')];
    const items = raw.filter(el => !raw.some(o => o !== el && o.contains(el)));
    if (items.length) return items;
    return [...panel.querySelectorAll('[role="button"], li')];
  };
  const descOf = (el) => {
    const d = el.querySelector('[class*="Desc"], [class*="desc"]');
    return d ? (d.innerText || '').trim() : '';
  };
  const labelsOf = (el) => [
    el.getAttribute('aria-label'), el.getAttribute('title'),
    el.getAttribute('alt'), descOf(el),
  ].filter(Boolean);
  const want = (name || '').trim();

  const findByName = () => {
    if (!want) return null;
    const items = collect();
    for (const el of items) {
      if (labelsOf(el).some(v => v === want)) return {el: el, how: 'exact'};
    }
    for (const el of items) {
      if (labelsOf(el).some(v => v.indexOf(want) >= 0)) return {el: el, how: 'partial'};
    }
    return null;
  };

  // 面板可能是虚拟渲染：没找到就滚一滚再找（最多三轮）
  let found = null;
  for (let round = 0; round < 4 && !found; round++) {
    found = findByName();
    if (found) break;
    let sc = null;
    if (panel.scrollHeight > panel.clientHeight + 10) {
      sc = panel;
    } else {
      for (const c of panel.querySelectorAll('div')) {
        const st = getComputedStyle(c);
        if (c.scrollHeight > c.clientHeight + 10 && /(auto|scroll)/.test(st.overflowY)) {
          sc = c;
          break;
        }
      }
    }
    if (!sc) break;
    sc.scrollTop += 320;
  }

  const items = collect();
  let hit = null, how = '';
  if (found) {
    hit = found.el;
    how = found.how;
  } else {
    const idx = Number(fallbackIndex);
    if (Number.isInteger(idx) && idx >= 0 && idx < items.length) {
      hit = items[idx];
      how = 'index';
    }
  }
  const avail = items.slice(0, 30)
    .map(el => (labelsOf(el)[0] || '').trim()).filter(Boolean);
  if (!hit) {
    return {
      clicked: false, total: items.length, avail: avail,
      reason: want ? ('面板里没有「' + want + '」（可见 ' + items.length + ' 项）')
                   : '未提供表情名且序号无效',
    };
  }
  try { hit.scrollIntoView({block: 'nearest'}); } catch (e) {}

  // 只定位+标记，不点击（2026-12-11 探针 v32 定案，推翻 v8）：
  // 发送处理器 onClick: ()=>{n(), e.handleSendEmoji(...)} 挂在表情项的
  // 子元素 .imgBox 上，外层 .emojiItem 没有 onClick；面板祖先
  // .emojiPanel 有 preventDefault+stopPropagation，从外层派发的合成
  // 点击全被吞（v8 打错位置才得出"合成点击到不了发送逻辑"的错误
  // 结论）。isTrusted 不检查：把事件合成派发到 imgBox 即可直接触发
  // 发送（v32d D1 实锤：POST message/send + 气泡回显）。所以这里
  // 打标打到 imgBox，点击上移到 send_sticker 的合成派发。
  for (const el of document.querySelectorAll('[data-sp-sticker-target]')) {
    el.removeAttribute('data-sp-sticker-target');
  }
  const clickable = hit.querySelector('[class*="imgBox"]')
    || hit.querySelector('img') || hit;
  clickable.setAttribute('data-sp-sticker-target', '1');
  const img = hit.querySelector('img');
  return {located: true, how: how, total: items.length, avail: avail,
          src: img ? (img.getAttribute('src') || '') : ''};
}
"""


def _restore_composer(page) -> None:
    """发表情后收尾：面板开着就再点一次表情按钮收起，焦点还给输入框。

    不用 Escape——Escape 有概率被浮层当成「关闭私信」，后面回读火花的
    find_conversation 就全没了；面板留着反而无害（读会话列表不受遮挡影响）。
    """
    try:
        if _sticker_panel(page) is not None and _click_first_visible(page, STICKER_BUTTONS):
            deadline = time.time() + 1.5
            while time.time() < deadline and _sticker_panel(page) is not None:
                page.wait_for_timeout(200)
        box = _find_input(page)
        if box:
            box.evaluate("el => el.focus()")
    except Exception:  # noqa: BLE001
        log.debug("收尾恢复输入框失败（不影响已发送结果）")


def send_sticker(page, friend_name: str, sticker_name: str,
                 *, fallback_index: int | None = None,
                 loose_title: bool = False) -> tuple[bool, str, str]:
    """给指定好友发一个抖音原生表情（比心、续火花贴纸等）。

    与 send_message 共用会话打开和标题校验；发送靠点表情面板里的项，
    点完回读「自己新出现的、含图的气泡」。终态判定借鉴 douyin-auto-fire
    的发送状态机简化版：连续两次采样都无失败标记、无转圈才算成功——
    干净气泡出现一下就直接判成功会把「点了没发出去」和「发了还在转圈」
    都误判成成功。

    返回 (ok, evidence, detail)：evidence = page_echo / none。
    """
    sticker_name = str(sticker_name or "").strip()
    if not sticker_name and fallback_index is None:
        return False, "none", "表情名为空"

    row, name = find_conversation(page, friend_name)
    if row is None:
        return False, "none", name

    log.info("打开会话（发表情）：%s", name)
    if not _open_chat(page, row, name):
        return False, "none", "点击会话后聊天窗没有打开"
    page.wait_for_timeout(1500)
    title = _chat_title(page)
    if not _title_matches(title, name, loose=loose_title):
        return False, "none", f"聊天窗口对象不符：想要 {name}，实际 {title}"
    if _find_input(page) is None:
        return False, "none", "聊天窗已打开但找不到输入框"

    # 基线：当前自己发出的含图气泡数。表情气泡没有文字，只能按图计数；
    # 图片被 SPARKFLOW_BLOCK_IMAGES 拦掉也不影响——img 元素和 src 属性还在。
    before = sum(1 for it in _bubbles(page, limit=20) if it["fromMe"] and it["imgs"] > 0)

    try:
        if not _open_sticker_panel(page):
            _debug_shot(page, "no-sticker-panel")
            return False, "none", "找不到表情按钮或表情面板未打开"

        # 先确认缩略图真的加载出来再点：图片被拦时面板全是裂图，点击无效
        # （2026-12-11 NAS 实锤）。观测不挡路——0 张也继续点，但失败时
        # detail 里带统计，下次一眼定性，不用再翻截图。
        thumbs_loaded, thumbs_total = _wait_sticker_thumbs(page)
        if thumbs_total and not thumbs_loaded:
            log.warning(
                "表情面板缩略图 0/%s 加载成功——图片请求疑似被拦截"
                "（SPARKFLOW_BLOCK_IMAGES 需为 0），点表情大概率无效",
                thumbs_total,
            )
        elif thumbs_total:
            log.info("表情面板缩略图已加载 %s/%s", thumbs_loaded, thumbs_total)

        idx = -1 if fallback_index is None else int(fallback_index)
        result = page.evaluate(_LOCATE_STICKER_JS, [sticker_name, idx])
        if not isinstance(result, dict) or not result.get("located"):
            reason = (result or {}).get("reason") or "表情项定位失败"
            avail = (result or {}).get("avail") or []
            if avail:
                log.info("表情面板可见项（前 30）：%s", "、".join(avail))
            _debug_shot(page, "sticker-not-found")
            return False, "none", f"{reason}；可见表情名已列在运行日志"

        # 点击前必须聚焦输入框（2026-12-11 探针 v7 实锤）：编辑器没焦点时
        # 点表情会被静默忽略——事件到达、面板可能还收起，但 0 请求 0 气泡。
        # 用 focus() 不用 click()：面板展开时盖住输入框，click 会超时（v5）。
        box = _find_input(page)
        if box is None:
            return False, "none", "表情项已定位但找不到输入框（无法聚焦）"
        try:
            box.focus(timeout=2000)
        except Exception:  # noqa: BLE001
            try:
                box.evaluate("el => el.focus()")
            except Exception as exc:  # noqa: BLE001
                return False, "none", f"输入框聚焦失败（{type(exc).__name__}）"

        # 顶部元素身份基线：紧跟合成点击前打标（面板已开、焦点已给，
        # 此后才可能有新节点插入 0 号位）——计数式回读漏判时的补充判据
        try:
            page.evaluate(_TOP_MARK_JS)
        except Exception:  # noqa: BLE001
            pass

        # 合成派发到 imgBox（v32 定案）：发送处理器挂在子元素 imgBox 上，
        # 且不检查 isTrusted——合成 pointer/mouse 全序列即可触发发送
        # （v32d D1 实锤 POST message/send + 气泡）。不用 locator 可信
        # 点击：晚间打开私信模块后 CDP 输入通道几秒内无条件死亡
        # （v32d M1→force→空等全灭），可信点击路线晚间不可用。
        try:
            click_ret = page.evaluate(_SYN_STICKER_CLICK_JS)
        except Exception as exc:  # noqa: BLE001
            log.warning("表情合成点击失败：%s：%s", type(exc).__name__, exc)
            _debug_shot(page, "sticker-click-failed")
            return False, "none", (
                f"表情项已定位并聚焦，但合成点击失败（{type(exc).__name__}）")
        if click_ret != "dispatched":
            log.warning("表情合成点击未派发：%s", click_ret)
            _debug_shot(page, "sticker-click-failed")
            return False, "none", (
                "表情项已定位并聚焦，但合成点击失败（打标元素不在 DOM）")
        log.info(
            "已合成点击表情项（匹配方式 %s，面板共 %s 项）",
            result.get("how"), result.get("total"),
        )

        start = time.time()
        # 16→30 秒（2026-12-17）：三例失败截图全在 16.4s 拍到已发出的
        # 贴纸——发送落地比回读窗口慢半拍，多留一半余量
        deadline = start + 30
        clean = 0
        saw_hit = False
        enter_done = False
        next_log = 0.0
        while time.time() < deadline:
            page.wait_for_timeout(500)
            hits = [it for it in _bubbles(page, limit=20)
                    if it["fromMe"] and it["imgs"] > 0]
            # 计数不增 ≠ 没发：列表封顶时新气泡挤进 0 号位、最旧的同款
            # 挤出窗口，数量原地踏步——顶部换新判据兜住这种漏判
            top_new = _top_new_from_me_img(page)
            if len(hits) > before or (top_new and bool(hits)):
                saw_hit = True
                top = hits[0]  # 最新在前
                if top["failed"]:
                    _debug_shot(page, "sticker-failed")
                    return False, "none", f"表情已发出但页面标记发送失败（{name}）"
                if top["pending"]:
                    clean = 0  # 还在转圈，等它转完再稳定采样
                    continue
                clean += 1
                if clean >= 2:
                    label = sticker_name or f"第 {fallback_index} 项"
                    return True, "page_echo", f"已发送表情「{label}」给 {name}，页面已回显"
            elif not enter_done and time.time() - start > 6:
                # 6 秒没出气泡：个别版本点表情是先落到输入框再发，补一次回车兜底
                enter_done = True
                log.info("点表情 6 秒未见回显，补一次 DOM 回车兜底")
                try:
                    box = _find_input(page)
                    if box:
                        box.evaluate(_DOM_ENTER_JS)
                except Exception:  # noqa: BLE001
                    pass
            now = time.time()
            if now >= next_log:
                # 采样日志：下次 no-echo 直接从日志分辨「计数没涨」还是
                # 「压根没进 DOM」，不用再拉截图猜
                log.info(
                    "回读采样 %ds：含图气泡 %s（基线 %s），顶部换新=%s",
                    int(now - start), len(hits), before, top_new)
                next_log = now + 5

        _debug_shot(page, "sticker-no-echo")
        tl, tt = _sticker_thumbs(page)
        thumb_note = f"，面板缩略图 {tl}/{tt} 已加载" if tt else "，面板读不到缩略图"
        if saw_hit:
            return False, "none", f"表情气泡出现过但一直未确认稳定（{name}{thumb_note}）"
        return False, "none", (
            f"点表情后 {int(deadline - start)} 秒内未见气泡回显"
            f"（{name}{thumb_note}）")
    finally:
        _restore_composer(page)
