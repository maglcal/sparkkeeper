"""私信入口链（2026-12-16 更新）：首选 /chat 整页 IM，回退轻页面，再回退推荐首页。

背景：open_im 一直 goto 推荐首页 /jingxuan（全站最重：72 张图片请求），
抓取/发送每次都硬扛信息流渲染。2026-12-07 改为首选轻页面 user/self；
2026-12-16 探针 v11 实测 /chat 整页 IM 更优——登录态下会话列表就是页面
本体，不用找私信入口、不用点击浮层。/chat 级每 2 秒一拍轮询
CHAT_POLL_ROUNDS 拍（20 秒上限）：它是加速级不是主链，渲染慢就降级
老链路（首轮固定 6+5 秒两拍贴实测基准上限，2026-12-16 17:28 生产
miss 实锤，故改轮询）。

detect_login 调用预算：/chat 级 unknown 时最多消费 CHAT_POLL_ROUNDS 次
（轮询拍数），之后 LOGIN/HOME 链与旧版一致。
"""
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from core.douyin import client as C


class _FakeEntry:
    def click(self, **kw):
        pass

    def bounding_box(self):
        return None


class _FakeContext:
    """假 context：模拟 profile 里有没有登录 cookie（2026-12-08 预检用）。"""

    def __init__(self, *, logged_in: bool):
        names = ["sessionid"] if logged_in else ["passport_csrf_token"]
        self._cookies = [{"name": n} for n in names]

    def cookies(self):
        return list(self._cookies)


class _FakePage:
    """可脚本化的假页面：记录 goto 顺序，私信入口有无可控。"""

    def __init__(self, *, has_entry: bool, logged_in_cookie: bool | None = None):
        self.gotos: list[str] = []
        self.has_entry = has_entry
        self.mouse = self
        # None 表示没有 context —— 走老的页面判定，兼容旧测试
        self.context = _FakeContext(logged_in=logged_in_cookie) \
            if logged_in_cookie is not None else None
        # 每次 goto 一段：该页上私信入口轮询了几轮（回归护栏用）
        self.poll_rounds: list[int] = []

    def goto(self, url, **kw):
        self.gotos.append(url)
        self.poll_rounds.append(0)

    def wait_for_timeout(self, ms):
        pass  # 假页面不真等

    def route(self, *a, **k):
        pass

    def query_selector(self, sel):
        return _FakeEntry() if self.has_entry else None

    def click(self, x, y):
        pass

    def locator(self, sel):
        class _Empty:
            def count(self):
                return 0

            def nth(self, i):
                raise AssertionError("no node")

            def inner_text(self, **kw):
                raise RuntimeError("no body")

        return _Empty()


def _state(name: str) -> C.LoginState:
    return C.LoginState(name, name)


class _OpenImMixin:
    """统一跑 open_im：把 _find_im_entry / detect_login 打桩。

    入口查找已从 query_selector(IM_ENTRY) 改成 _find_im_entry（多候选），
    假页面靠 patch 这个函数模拟"入口有没有"，并在每轮给 poll_rounds 计数。
    """

    def _run(self, page, detect):
        def fake_find(pg):
            if pg.poll_rounds:
                pg.poll_rounds[-1] += 1
            return _FakeEntry() if pg.has_entry else None

        stack = ExitStack()
        stack.enter_context(patch.object(C, "_find_im_entry", side_effect=fake_find))
        if isinstance(detect, list):
            det = stack.enter_context(patch.object(C, "detect_login", side_effect=detect))
        else:
            det = stack.enter_context(patch.object(C, "detect_login", return_value=detect))
        with stack:
            state = C.open_im(page, block_images=True)
        return state, det


class TestOpenImEntryChain(_OpenImMixin, unittest.TestCase):
    def test_chat_direct_hit_single_goto(self):
        # /chat 首拍就出会话列表：一次导航结束，不碰轻入口也不碰首页
        page = _FakePage(has_entry=False)
        st, _ = self._run(page, _state("logged_in"))
        self.assertEqual(st.state, "logged_in")
        self.assertEqual(page.gotos, [C.CHAT_URL])

    def test_chat_need_login_returns_immediately(self):
        # /chat 直接报未登录（登录墙）：明确结论，不浪费后面两级
        page = _FakePage(has_entry=False)
        st, _ = self._run(page, _state("need_login"))
        self.assertEqual(st.state, "need_login")
        self.assertEqual(page.gotos, [C.CHAT_URL])

    def test_chat_unknown_falls_to_light_entry(self):
        # /chat 轮询拍数耗尽都没出会话（渲染慢/改版）：降级轻入口，轻入口首拍命中
        page = _FakePage(has_entry=True)
        st, _ = self._run(page, [_state("unknown")] * C.CHAT_POLL_ROUNDS
                          + [_state("logged_in")])
        self.assertEqual(st.state, "logged_in")
        self.assertEqual(page.gotos, [C.CHAT_URL, C.LOGIN_URL])

    def test_light_entry_alone_when_dialog_opens(self):
        # /chat 轮询耗尽 unknown + 轻页面找到入口点开浮层：全程不碰推荐首页
        page = _FakePage(has_entry=True)
        st, _ = self._run(page, [_state("unknown")] * C.CHAT_POLL_ROUNDS
                          + [_state("unknown"), _state("logged_in")])
        self.assertEqual(st.state, "logged_in")
        self.assertEqual(page.gotos, [C.CHAT_URL, C.LOGIN_URL])

    def test_falls_back_to_home_when_light_entry_has_no_im(self):
        # 轻页面渲染不出私信入口 → 回退推荐首页；首页也 unknown → 重载一次
        page = _FakePage(has_entry=False)
        st, _ = self._run(page, _state("unknown"))
        self.assertEqual(st.state, "unknown")
        self.assertEqual(page.gotos, [C.CHAT_URL, C.LOGIN_URL,
                                      C.HOME_URL, C.HOME_URL])

    def test_light_entry_polls_full_20_rounds_before_fallback(self):
        # 回归护栏（2026-12-07 NAS 日志）：轻入口只给 8 轮（16 秒），慢机上
        # 23:04:10 进 user/self、23:04:48 就被判"没渲染"回退——预算不足误判
        # 和当年"2.5 秒判死弹层"是同一类错误。轻入口必须与首页同档 20 轮。
        # /chat 级不轮询私信入口（会话列表就是页面本体），poll_rounds 记 0。
        page = _FakePage(has_entry=False)
        self._run(page, _state("unknown"))
        self.assertEqual(page.poll_rounds, [0, 20, 20, 20])

    def test_need_login_never_falls_back(self):
        # 明确未登录：哪级命中都直接返回，不能再浪费一轮导航
        page = _FakePage(has_entry=False)
        st, _ = self._run(page, _state("need_login"))
        self.assertEqual(st.state, "need_login")
        self.assertEqual(page.gotos, [C.CHAT_URL])


class TestOpenImLoginPrecheck(_OpenImMixin, unittest.TestCase):
    """2026-12-08：NAS 轻入口复现的定位与修复。"""

    def test_no_cookie_fails_fast_without_any_navigation(self):
        # profile 无登录 cookie：秒判 need_login，不再空等 3 轮入口轮询
        page = _FakePage(has_entry=False, logged_in_cookie=False)
        st, det = self._run(page, _state("unknown"))
        self.assertEqual(st.state, "need_login")
        self.assertIn("cookie", st.detail)
        self.assertEqual(page.gotos, [])
        det.assert_not_called()

    def test_clicked_no_conversation_reloads_light_not_home(self):
        # 入口找到并点开、会话列表没出（NAS 日志的真实症状）：重载轻入口，
        # 不再回退信息流最重的首页白扔 40 秒。/chat 级轮询耗尽 unknown 打头。
        page = _FakePage(has_entry=True, logged_in_cookie=True)
        st, _ = self._run(page, _state("unknown"))
        self.assertEqual(st.state, "unknown")
        self.assertEqual(page.gotos, [C.CHAT_URL, C.LOGIN_URL,
                                      C.LOGIN_URL, C.LOGIN_URL])

    def test_entry_missing_still_falls_back_to_home(self):
        # 入口确实没渲染（detail 以"私信入口"开头）：保留回退首页的老路径
        page = _FakePage(has_entry=False, logged_in_cookie=True)
        st, _ = self._run(page, _state("unknown"))
        self.assertEqual(st.state, "unknown")
        self.assertEqual(page.gotos, [C.CHAT_URL, C.LOGIN_URL,
                                      C.HOME_URL, C.HOME_URL])


class TestFindImEntryCandidates(unittest.TestCase):
    """2026-12-08 根因：抖音改版后 data-e2e="im-entry" 在某些 profile 上消失。"""

    def _page(self, hits: dict):
        """按选择器命中数造一个假 page，记录 _find_im_entry 试过哪些候选。"""
        class _Node:
            def __init__(self, visible=True):
                self._visible = visible

            def is_visible(self):
                return self._visible

        class _Loc:
            def __init__(self, n, visible=True):
                self._n = n
                self._visible = visible

            def count(self):
                return self._n

            def nth(self, i):
                return _Node(self._visible)

        class _P:
            def __init__(self):
                self.tried = []

            def locator(self, sel):
                self.tried.append(sel)
                n, visible = hits.get(sel, (0, False))
                return _Loc(n, visible)

        return _P()

    def test_old_e2e_short_circuits(self):
        # 本地老结构：第一个候选就命中，不再试后面的
        page = self._page({C.IM_ENTRY: (1, True)})
        self.assertIsNotNone(C._find_im_entry(page))
        self.assertEqual(page.tried, [C.IM_ENTRY])

    def test_text_candidate_finds_entry_when_old_e2e_gone(self):
        # NAS 新结构：老 data-e2e count=0，但顶栏"消息"文字父容器命中
        text_sel = C.IM_ENTRY_CANDIDATES[-1]
        page = self._page({C.IM_ENTRY: (0, False), text_sel: (1, True)})
        self.assertIsNotNone(C._find_im_entry(page))
        # 逐个试到文字候选才停（中间两个 data-e2e 候选也试过，count=0）
        self.assertEqual(page.tried, list(C.IM_ENTRY_CANDIDATES))
        self.assertEqual(page.tried[-1], text_sel)

    def test_invisible_node_is_skipped(self):
        # 节点在 DOM 里但不可见（浮层缓存）不算入口，继续试到文字候选
        page = self._page({C.IM_ENTRY: (1, False), C.IM_ENTRY_CANDIDATES[-1]: (1, True)})
        self.assertIsNotNone(C._find_im_entry(page))
        self.assertEqual(page.tried, list(C.IM_ENTRY_CANDIDATES))

    def test_all_missing_returns_none(self):
        page = self._page({})
        self.assertIsNone(C._find_im_entry(page))
        self.assertEqual(page.tried, list(C.IM_ENTRY_CANDIDATES))


class TestDetectLoginWallTexts(unittest.TestCase):
    """2026-12-08 根因二：登录墙文案匹配不上，误报 unknown 空转。

    本地探针实测：点顶栏"消息"后弹的是登录双重验证墙，文案是
    「登录后即可查看私信消息/立即登录/接收短信验证码」——旧词表
    ("扫码登录","验证码登录","手机号登录","登录后查看") 一条都不匹配。
    """

    def _page_with_text(self, text: str, *, conv_visible: bool = False):
        """假 page：body.inner_text 返回 text，会话列表按 conv_visible 定。"""
        class _Conv:
            def count(self):
                return 1 if conv_visible else 0

            def nth(self, i):
                class _Row:
                    def is_visible(self):
                        return conv_visible
                return _Row()

        class _Body:
            def inner_text(self, **kw):
                return text

        class _P:
            def locator(self, sel):
                if sel == C.CONV_ITEM:
                    return _Conv()
                if sel == "body":
                    return _Body()
                raise AssertionError(f"unexpected selector {sel}")

        return _P()

    def test_new_im_login_wall_text_detected(self):
        # 抖音新私信登录墙：旧词表匹配不上，新词表必须命中
        text = "搜索\n充钻石\n通知\n消息\n登录后即可查看私信消息\n立即登录\n投稿"
        st = C.detect_login(self._page_with_text(text))
        self.assertEqual(st.state, "need_login")
        self.assertIn("重新登录", st.detail)

    def test_two_factor_verify_text_detected(self):
        # 二次验证弹层：本地探针点消息 6 秒后真会出现这段
        text = "作品\n推荐\n" + "x" * 1500 + "\n登录双重验证\n当前账号已开启登录双重验证，本次登录需额外进行一次身份确认\n接收短信验证码\n手机刷脸验证\n验证登录密码"
        st = C.detect_login(self._page_with_text(text))
        self.assertEqual(st.state, "need_login")
        self.assertIn("验证", st.detail)

    def test_text_beyond_800_chars_detected(self):
        # 验证文案在 1500 字之后：旧 limit=800 读不到，新 limit=3000 必须读到
        text = "个人主页\n" + "内" * 2000 + "\n短信已发送至 176******79"
        st = C.detect_login(self._page_with_text(text))
        self.assertEqual(st.state, "need_login")

    def test_conv_visible_wins_over_login_text(self):
        # 会话可见时优先判已登录（缓存 DOM 里可能残留登录墙文本）
        text = "会话列表\n扫码登录"
        st = C.detect_login(self._page_with_text(text, conv_visible=True))
        self.assertEqual(st.state, "logged_in")

    def test_no_conv_no_login_text_is_unknown(self):
        st = C.detect_login(self._page_with_text("精选\n推荐\n关注\n朋友"))
        self.assertEqual(st.state, "unknown")


if __name__ == "__main__":
    unittest.main()
