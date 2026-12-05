"""主题一致性约束：弹窗与其它浮层必须跟随沙漠暖色体系。

背景：0.2.0-26 之前 `.modal-box` 写死了早期扫码弹窗的深海蓝
（rgba(24,36,62) / rgba(10,15,28)），赞赏弹窗复用它后与暖色界面割裂，
用户直接看出来「颜色没跟随主题」。这里把规则钉死，避免以后再写死冷色。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS = ROOT / "app" / "webui" / "static" / "style.css"

# 曾经写死过的冷蓝系，一旦复现说明又把主题改回去了
COLD_BLUES = (
    "24,36,62",    # 旧弹窗渐变起点
    "10,15,28",    # 旧弹窗渐变终点
    "6,9,16",      # 旧屏幕预览底
    "30,41,59",    # tailwind slate-800 系
    "17,24,39",    # tailwind gray-900 系
)


class ThemeConsistencyTest(unittest.TestCase):
    def setUp(self):
        self.css = CSS.read_text(encoding="utf-8")

    def test_modal_background_is_token_not_hardcoded(self):
        self.assertIn("--modal-bg:", self.css, "弹窗底色必须定义为主题变量")
        self.assertIn("--modal-line:", self.css, "弹窗描边必须定义为主题变量")
        self.assertIn("background:var(--modal-bg)", self.css,
                      ".modal-box 必须引用 --modal-bg，不能写死颜色")

    def test_no_cold_blue_hardcoded(self):
        for token in COLD_BLUES:
            self.assertNotIn(token, self.css,
                             f"发现冷蓝硬编码 rgba({token})，弹窗/浮层必须跟随暖色主题")

    def test_modal_spring_colors_are_warm(self):
        """弹窗渐变两端都应是暖色：R > G > B。"""
        m = re.search(r"--modal-bg:\s*linear-gradient\([^;]+?rgba\((\d+),(\d+),(\d+)", self.css)
        self.assertIsNotNone(m, "未找到 --modal-bg 渐变起点")
        r, g, b = (int(x) for x in m.groups())
        self.assertGreater(r, g, f"弹窗底色偏冷：R={r} 应大于 G={g}")
        self.assertGreater(g, b, f"弹窗底色偏蓝：G={g} 应大于 B={b}")

    def test_all_modal_like_layers_use_warm_tokens(self):
        """带 backdrop 的浮层（弹窗、屏幕预览）不得残留冷色背景。"""
        for block in re.findall(r"\.[a-z-]+(?:-box|-wrap)\{[^}]*background:[^}]*\}", self.css):
            if "backdrop" in block:
                continue
            for token in COLD_BLUES:
                self.assertNotIn(token, block, f"浮层背景仍是冷色：{block[:60]}")


if __name__ == "__main__":
    unittest.main()
