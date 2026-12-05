"""关于页：版本、使用说明、更新记录与署名的完整性。

关于页是用户判断「这东西还更不更新、是谁做的」的唯一入口，
文案写漏或版本没跟上都会直接暴露给用户，所以用测试钉住结构。
"""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "webui" / "static"
ABOUT = ROOT / "app" / "about.json"


class TestAboutData(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(ABOUT.read_text(encoding="utf-8"))

    def test_required_fields(self):
        for key in ("name", "code", "tagline", "summary", "usage", "updates", "author"):
            self.assertIn(key, self.data, f"about.json 缺字段 {key}")
            self.assertTrue(self.data[key], f"about.json 的 {key} 不能为空")

    def test_usage_steps_are_complete(self):
        usage = self.data["usage"]
        self.assertGreaterEqual(len(usage), 3, "使用说明至少要覆盖登录/选好友/设时间")
        for step in usage:
            self.assertTrue(step.get("title"), "使用说明每步要有标题")
            self.assertTrue(step.get("text"), "使用说明每步要有说明文字")

    def test_first_update_matches_app_version(self):
        version = (ROOT / "app" / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(
            self.data["updates"][0]["version"],
            version,
            "发版时 about.json 的 updates 首条必须同步为新版本",
        )
        for item in self.data["updates"]:
            self.assertTrue(item.get("title") and item.get("text"))

    def test_signature_is_present(self):
        author = self.data["author"]
        self.assertEqual(author.get("name"), "许诺")
        self.assertTrue(author.get("sign"), "署名文字不能为空")
        self.assertIn("遇见你", author["sign"])


class TestAboutFrontend(unittest.TestCase):
    def test_nav_and_card_exist(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-view="about"', html, "菜单里缺少「关于」")
        self.assertIn('id="aboutCard"', html, "缺少关于页容器")
        self.assertIn("about:'accounts'", html, "移动端需要把关于归到「我的」标签下")
        # 菜单顺序：关于必须排在运行日志之后（即最后一项）
        self.assertLess(html.index('data-view="logs"'), html.index('data-view="about"'))

    def test_frontend_loads_about_api(self):
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        self.assertIn("/api/about", js)
        self.assertIn("loadAbout()", js)


class TestAboutApi(unittest.TestCase):
    def test_endpoint_injects_version(self):
        import sys

        sys.path.insert(0, str(ROOT / "app"))
        from fastapi.testclient import TestClient

        from webui.app import app

        client = TestClient(app)
        res = client.get("/api/about")
        # 未设 token 时只信任内网来源；TestClient 的来源是 testclient，会被拦成 401，
        # 这里用设置 token 的方式走 Bearer 鉴权。
        if res.status_code == 401:
            import os

            os.environ["SPARKFLOW_UI_TOKEN"] = "about-test"
            try:
                res = client.get("/api/about", headers={"Authorization": "Bearer about-test"})
            finally:
                os.environ.pop("SPARKFLOW_UI_TOKEN", None)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["version"], (ROOT / "app" / "VERSION").read_text(encoding="utf-8").strip())
        self.assertEqual(body["author"]["name"], "许诺")


if __name__ == "__main__":
    unittest.main()
