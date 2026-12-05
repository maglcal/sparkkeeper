"""赞赏入口：只在真有赞赏码时出现，且不打扰使用。

赞赏是个容易惹人烦的功能——横幅、弹窗、倒计时都会让人反感。
这里的约定是：一条小字加一个文字按钮，放在关于页最底，用户主动点才弹码；
赞赏码图片不存在时整个入口都不渲染，绝不留一个点了没反应的按钮。
"""
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "webui" / "static"
ABOUT = ROOT / "app" / "about.json"


def _client():
    sys.path.insert(0, str(ROOT / "app"))
    from fastapi.testclient import TestClient

    from webui.app import app

    return TestClient(app)


def _get_about(client):
    res = client.get("/api/about")
    if res.status_code == 401:  # 没设 token 时来源会被拦，走 Bearer 鉴权
        os.environ["SPARKFLOW_UI_TOKEN"] = "reward-test"
        try:
            res = client.get("/api/about", headers={"Authorization": "Bearer reward-test"})
        finally:
            os.environ.pop("SPARKFLOW_UI_TOKEN", None)
    assert res.status_code == 200, res.text
    return res.json()


class TestSupportConfig(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(ABOUT.read_text(encoding="utf-8"))

    def test_support_copy_is_present(self):
        sup = self.data.get("support")
        self.assertIsInstance(sup, dict, "about.json 缺 support 文案")
        for key in ("entry", "title", "text", "hint"):
            self.assertTrue(sup.get(key), f"support 缺 {key}")

    def test_support_copy_stays_low_pressure(self):
        sup = self.data["support"]
        joined = "".join(str(v) for v in sup.values())
        for word in ("打赏", "捐赠", "赞助", "请务必", "必须"):
            self.assertNotIn(word, joined, f"赞赏文案不该用「{word}」这类施压字眼")
        self.assertIn("不影响", sup["text"], "要说明赞赏不影响功能，去掉用户的心理负担")

    def test_author_has_no_role_suffix(self):
        author = self.data["author"]
        self.assertEqual(author.get("name"), "许诺")
        self.assertNotIn("role", author, "署名只留名字，不再带「设计与开发」")


class TestSupportAvailability(unittest.TestCase):
    IMAGE = STATIC / "reward.png"

    def setUp(self):
        self.client = _client()
        self._backup = self.IMAGE.read_bytes() if self.IMAGE.exists() else None
        if self.IMAGE.exists():
            self.IMAGE.unlink()

    def tearDown(self):
        if self._backup is not None:
            self.IMAGE.write_bytes(self._backup)
        elif self.IMAGE.exists():
            self.IMAGE.unlink()

    def test_hidden_when_image_missing(self):
        body = _get_about(self.client)
        self.assertFalse(body["support"]["available"], "没有赞赏码时不能显示入口")

    def test_shown_when_image_present(self):
        self.IMAGE.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        body = _get_about(self.client)
        self.assertTrue(body["support"]["available"])
        self.assertEqual(body["support"]["image"], "/static/reward.png")

    def test_image_path_is_basename_only(self):
        data = json.loads(ABOUT.read_text(encoding="utf-8"))
        original = data["support"].get("image")
        try:
            data["support"]["image"] = "../../etc/passwd"
            ABOUT.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            body = _get_about(self.client)
            # 无论 payload 怎么写，只允许 static 目录下的文件名
            self.assertNotIn("..", body["support"]["image"])
            self.assertTrue(body["support"]["image"].startswith("/static/"))
        finally:
            data["support"].pop("image", None)
            if original:
                data["support"]["image"] = original
            ABOUT.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class TestSupportFrontend(unittest.TestCase):
    def test_entry_and_modal_exist(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="aboutThanks"', html)
        self.assertIn('id="rewardBtn"', html)
        self.assertIn('id="rewardModal"', html)
        idx = html.index('id="rewardModal"')
        self.assertIn('class="modal hidden"', html[idx - 80:idx + 80],
                      "赞赏弹窗必须默认隐藏，不能一进页面就弹")

    def test_entry_is_last_block_in_about(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        about = html[html.index('id="aboutCard"'):]
        about = about[:about.index("</section>")]
        # 0.2.0-37 起署名与赞赏同排（.about-foot 收尾），其后只跟一行免责声明；
        # 关键约束不变：入口不能插在正文（使用说明/更新记录）中间。
        self.assertGreater(about.index('id="aboutThanks"'), about.index('id="aboutUpdates"'),
                           "赞赏入口放在正文之后，不插在使用说明/更新记录中间")
        foot = about[about.index('about-foot'):]
        self.assertIn('id="aboutSign"', foot[:foot.index('id="aboutThanks"')],
                      "署名与赞赏必须在同一排（.about-foot 内署名在前）")

    def test_frontend_guards_on_available(self):
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        self.assertIn("sup.available", js, "前端必须按 available 决定是否显示入口")
        self.assertIn("openReward", js)
        self.assertIn("Escape", js, "赞赏弹窗要能用 Esc 关掉")


if __name__ == "__main__":
    unittest.main()
