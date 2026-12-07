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


class _FakePage:
    """可脚本化的假页面：记录 goto 顺序，私信入口有无可控。"""

    def __init__(self, *, has_entry: bool):
        self.gotos: list[str] = []
        self.has_entry = has_entry
        self.mouse = self

    def goto(self, url, **kw):
        self.gotos.append(url)

    def wait_for_timeout(self, ms):
        pass  # 假页面不真等

    def route(self, *a, **k):
        pass

    def query_selector(self, sel):
        return _FakeEntry() if self.has_entry else None

    def click(self, x, y):
        pass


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

    def test_need_login_never_falls_back(self):
        # 明确未登录：哪级命中都直接返回，不能再浪费一轮首页导航
        page = _FakePage(has_entry=False)
        with patch.object(C, "detect_login", return_value=_state("need_login")):
            st = C.open_im(page, block_images=True)
        self.assertEqual(st.state, "need_login")
        self.assertEqual(page.gotos, [C.LOGIN_URL])


if __name__ == "__main__":
    unittest.main()
