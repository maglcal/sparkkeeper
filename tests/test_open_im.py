"""私信浮层入口链（2026-12-07）：首选轻页面 user/self，回退推荐首页。

背景：open_im 一直 goto 推荐首页 /jingxuan（全站最重：72 张图片请求），
抓取/发送每次都硬扛信息流渲染。登录页已实测 user/self 轻得多（18 张），
私信入口是全站顶栏组件，登录态下哪个页面都挂着——所以抓私信也先走
轻页面，找不到入口再回退首页保底。
"""
import unittest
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
        # 每次 goto 一段：该页上 im-entry 轮询了几轮（回归护栏用）
        self.poll_rounds: list[int] = []

    def goto(self, url, **kw):
        self.gotos.append(url)
        self.poll_rounds.append(0)

    def wait_for_timeout(self, ms):
        pass  # 假页面不真等

    def route(self, *a, **k):
        pass

    def query_selector(self, sel):
        if self.poll_rounds:
            self.poll_rounds[-1] += 1
        return _FakeEntry() if self.has_entry else None

    def click(self, x, y):
        pass

    def locator(self, sel):
        class _Empty:
            def count(self):
                return 0

            def nth(self, i):
                raise AssertionError("no node")

        return _Empty()


def _state(name: str) -> C.LoginState:
    return C.LoginState(name, name)


class TestOpenImEntryChain(unittest.TestCase):
    def test_light_entry_alone_when_dialog_opens(self):
        # 轻页面上就能找到私信入口：全程只 goto 一次 user/self，不碰推荐首页
        page = _FakePage(has_entry=True)
        with patch.object(C, "detect_login",
                          side_effect=[_state("unknown"), _state("logged_in")]):
            st = C.open_im(page, block_images=True)
        self.assertEqual(st.state, "logged_in")
        self.assertEqual(page.gotos, [C.LOGIN_URL])

    def test_logged_in_on_arrival_single_goto(self):
        # 会话列表直接可见（浮层已开）：一次导航就结束
        page = _FakePage(has_entry=False)
        with patch.object(C, "detect_login", return_value=_state("logged_in")):
            st = C.open_im(page, block_images=True)
        self.assertEqual(st.state, "logged_in")
        self.assertEqual(page.gotos, [C.LOGIN_URL])

    def test_falls_back_to_home_when_light_entry_has_no_im(self):
        # 轻页面渲染不出私信入口 → 回退推荐首页；首页也 unknown → 重载一次
        page = _FakePage(has_entry=False)
        with patch.object(C, "detect_login", return_value=_state("unknown")):
            st = C.open_im(page, block_images=True)
        self.assertEqual(st.state, "unknown")
        self.assertEqual(page.gotos, [C.LOGIN_URL, C.HOME_URL, C.HOME_URL])

    def test_light_entry_polls_full_20_rounds_before_fallback(self):
        # 回归护栏（2026-12-07 NAS 日志）：轻入口只给 8 轮（16 秒），慢机上
        # 23:04:10 进 user/self、23:04:48 就被判"没渲染"回退——预算不足误判
        # 和当年"2.5 秒判死弹层"是同一类错误。轻入口必须与首页同档 20 轮。
        page = _FakePage(has_entry=False)
        with patch.object(C, "detect_login", return_value=_state("unknown")):
            C.open_im(page, block_images=True)
        self.assertEqual(page.poll_rounds, [20, 20, 20])

    def test_need_login_never_falls_back(self):
        # 明确未登录：哪级命中都直接返回，不能再浪费一轮首页导航
        page = _FakePage(has_entry=False)
        with patch.object(C, "detect_login", return_value=_state("need_login")):
            st = C.open_im(page, block_images=True)
        self.assertEqual(st.state, "need_login")
        self.assertEqual(page.gotos, [C.LOGIN_URL])


class TestOpenImLoginPrecheck(unittest.TestCase):
    """2026-12-08：NAS 轻入口复现的定位与修复。"""

    def test_no_cookie_fails_fast_without_any_navigation(self):
        # profile 无登录 cookie：秒判 need_login，不再空等 3 轮入口轮询
        page = _FakePage(has_entry=False, logged_in_cookie=False)
        with patch.object(C, "detect_login", return_value=_state("unknown")) as det:
            st = C.open_im(page, block_images=True)
        self.assertEqual(st.state, "need_login")
        self.assertIn("cookie", st.detail)
        self.assertEqual(page.gotos, [])
        det.assert_not_called()

    def test_clicked_no_conversation_reloads_light_not_home(self):
        # 入口找到并点开、会话列表没出（NAS 日志的真实症状）：重载轻入口，
        # 不再回退信息流最重的首页白扔 40 秒
        page = _FakePage(has_entry=True, logged_in_cookie=True)
        with patch.object(C, "detect_login", return_value=_state("unknown")):
            st = C.open_im(page, block_images=True)
        self.assertEqual(st.state, "unknown")
        self.assertEqual(page.gotos, [C.LOGIN_URL, C.LOGIN_URL, C.LOGIN_URL])

    def test_entry_missing_still_falls_back_to_home(self):
        # 入口确实没渲染（detail 以"私信入口"开头）：保留回退首页的老路径
        page = _FakePage(has_entry=False, logged_in_cookie=True)
        with patch.object(C, "detect_login", return_value=_state("unknown")):
            st = C.open_im(page, block_images=True)
        self.assertEqual(st.state, "unknown")
        self.assertEqual(page.gotos, [C.LOGIN_URL, C.HOME_URL, C.HOME_URL])


if __name__ == "__main__":
    unittest.main()
