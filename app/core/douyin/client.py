"""抖音网页版私信操作：登录判定、会话定位、火花状态读取、发消息。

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
# 带 modal 参数进来会直接弹登录框；/message 路由已废弃（404「页面不见啦」），
# 私信是首页上的浮层，不是独立页面。
LOGIN_URL = "https://www.douyin.com/?modal_id=login"

IM_ENTRY = '[data-e2e="im-entry"]'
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

LOGIN_TEXTS = ("扫码登录", "验证码登录", "手机号登录", "登录后查看")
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

    text = _visible_text(page)
    for hint in LOGIN_TEXTS:
        if hint in text:
            return LoginState("need_login", f"页面提示「{hint}」")
    return LoginState("unknown", "既没看到会话列表，也没看到登录提示")


def block_resources(page, *, images: bool = False, third_party_docs: bool = False) -> None:
    """屏蔽视频/音频/字体（可选：图片、第三方 iframe 文档）资源请求。

    实测坑（2026-12-03）：NAS 上 Xvfb 软件渲染，首页视频信息流会把
    Chromium 渲染进程拖到假死——page.goto 之后所有协议调用全部挂起，
    请求永远不返回。会话列表/私信只需要文字和头像，视频一律掐掉。

    images=True 用于抓取/发送场景：抖音首页封面图请求量极大，拦掉能明显
    降低渲染内存。只 abort 网络请求，`img.src` 属性仍然可读，所以火花图标
    （靠 src 里是否含 gray 判断熄灭）的识别不受影响。
    登录页必须传 False —— 二维码就是图片。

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
    """只拦视频/音频（登录页用）。"""
    block_resources(page, images=False)


# 旧名保留：open_im 等处仍按私有名调用
_block_heavy_media = block_media


def open_im(page, *, wait_ms: int = OPEN_IM_WAIT_MS, block_images: bool | None = None) -> LoginState:
    """打开首页并点开私信浮层。返回登录状态。

    unknown（既没会话列表也没登录提示）多为抖音页面偶发没渲染出来，
    重载首页再试一次即可自愈；need_login 是明确的未登录，不重试。

    block_images 默认跟随 SPARKFLOW_BLOCK_IMAGES（默认开）：抓会话/读火花
    只需要文字，封面图不加载能省一大截内存。登录页不走这里。
    """
    if block_images is None:
        block_images = os.getenv("SPARKFLOW_BLOCK_IMAGES", "1").strip().lower() \
            not in ("0", "false", "no", "off")

    def _attempt() -> LoginState:
        log.info("打开抖音首页 %s", HOME_URL)
        block_resources(page, images=block_images, third_party_docs=True)
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(6000)

        if detect_login(page).state == "logged_in":
            return LoginState("logged_in", "首页已直接显示会话列表")

        # 入口渲染要 8 秒以上（实测 6 秒时还没有，8 秒时在），轮询等它出现
        entry = None
        for _ in range(10):
            try:
                entry = page.query_selector(IM_ENTRY)
            except Exception:  # noqa: BLE001
                entry = None
            if entry is not None:
                break
            page.wait_for_timeout(2000)
        if entry is None:
            return LoginState("need_login", "页面上找不到私信入口，可能未登录")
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

        page.wait_for_timeout(wait_ms)
        state = detect_login(page)
        if state.state != "logged_in":
            # 会话列表有时要等接口回来才渲染
            page.wait_for_timeout(5000)
            state = detect_login(page)
        return state

    state = _attempt()
    if state.state == "unknown":
        # 偶发：页面没渲染出来；重载再试一次
        log.warning("私信浮层识别为 unknown，重载首页重试一次")
        state = _attempt()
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
    """
    try:
        return page.evaluate(
            """() => {
            const dlg = document.querySelector('[data-e2e="im-dialog"]');
            if (!dlg) return '';
            const nodes = [...dlg.querySelectorAll('[class*="ChatHeader"][class*="title"]')];
            for (const n of nodes.reverse()) {   // 由内向外，取最里层
                const t = (n.innerText || '').trim().split('\\n')[0];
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
    """
    try:
        return page.evaluate(
            """(limit) => {
            const items = [...document.querySelectorAll('[data-e2e="msg-item-content"]')];
            return items.slice(0, limit).map(el => {
                let a = el, fromMe = false, failed = false;
                for (let k = 0; k < 7 && a; k++) {
                    const c = (a.className || '').toString();
                    if (c.includes('isFromMe')) fromMe = true;
                    if (/fail|error|resend/i.test(c)) failed = true;
                    a = a.parentElement;
                }
                return {text: (el.innerText || '').trim().slice(0, 80), fromMe, failed};
            });
        }""",
            limit,
        )
    except Exception:  # noqa: BLE001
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


# 输入框候选：主选择器失效时逐个尝试（抖音改版时 data-e2e 可能变）
INPUT_SELECTORS = (
    '[data-e2e="msg-input"] [contenteditable="true"]',
    '[data-e2e="msg-input"]',
    '[data-e2e="im-dialog"] [contenteditable="true"]',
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
      el.dispatchEvent(new Ctor(type, base));
    }
  }
  return true;
}
"""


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


def send_message(page, friend_name: str, text: str) -> tuple[bool, str, str]:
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
    if title and _norm(title) != _norm(name):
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

    sent = False
    try:
        page.keyboard.press("Enter")
        sent = True
        log.info("已回车发送（keyboard）")
    except Exception as exc:  # noqa: BLE001
        log.info("keyboard 回车失败：%s，改用 DOM 回车", type(exc).__name__)
    if not sent:
        try:
            box.evaluate(_DOM_ENTER_JS)
        except Exception as exc:  # noqa: BLE001
            return False, "none", f"回车发送失败：{type(exc).__name__}"

    # 回读：自己发出的这条文本出现了新的气泡、且无失败标记。
    # 不用气泡总数比较——DOM 只保留最近若干条，发前发后都取到上限，数量不会变。
    deadline = time.time() + SEND_WAIT_MS / 1000 + 4
    probe = _norm(text)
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
