"""控制台静态资源：favicon 三件套存在且被首页引用。

图标缺失时浏览器标签页只会显示默认地球/白纸，用户很容易以为是野路子页面；
这里钉住文件名与引用，避免打包时漏拷。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "webui" / "static"


class TestFavicon(unittest.TestCase):
    def test_icon_files_exist(self):
        for name in ("favicon.ico", "favicon.png", "apple-touch-icon.png"):
            path = STATIC / name
            self.assertTrue(path.is_file(), f"缺少 {name}")
            self.assertGreater(path.stat().st_size, 1000, f"{name} 太小，可能是空文件")

    def test_index_references_icons(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        for name in ("favicon.ico", "favicon.png", "apple-touch-icon.png"):
            self.assertIn(f"/static/{name}", html)
        self.assertRegex(html, r'<link[^>]+rel="icon"')
        # 移动端地址栏配色跟沙漠底图同色系，别退回默认白
        self.assertRegex(html, r'<meta[^>]+name="theme-color"[^>]+content="#[0-9a-fA-F]{6}"')

    def test_referenced_icons_all_exist(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        refs = re.findall(r'href="(/static/[^"]+)"', html)
        self.assertTrue(refs)
        for ref in refs:
            self.assertTrue((STATIC / ref.split("/static/", 1)[1]).is_file(), ref)


if __name__ == "__main__":
    unittest.main()
