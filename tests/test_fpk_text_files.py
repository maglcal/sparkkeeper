"""fpk 包内文本文件的形态约束。

教训（0.2.0-27）：`cmd/uninstall_init` 与 `cmd/uninstall_callback` 在 Windows 上
保存成了 CRLF，打进 fpk 后在飞牛（Linux）上执行时报
    $'\r': command not found
随后 `case ... in` 处语法错误退出，卸载脚本等于从未运行——
用户选了「删除所有数据」却什么都没删。打包脚本已加行尾归一，
这里再加一道本地拦截，避免问题留到安装后才暴露。
"""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FPK = ROOT / "fpk"


class FpkTextFilesTest(unittest.TestCase):
    def test_cmd_scripts_are_lf(self):
        for script in sorted((FPK / "cmd").iterdir()):
            if not script.is_file():
                continue
            raw = script.read_bytes()
            self.assertNotIn(
                b"\r\n", raw,
                f"{script.name} 含 CRLF，进 Linux 会报 $'\\r': command not found",
            )

    def test_cmd_scripts_have_plain_shebang(self):
        for script in sorted((FPK / "cmd").iterdir()):
            if not script.is_file():
                continue
            head = script.read_bytes()[:16]
            self.assertFalse(head.startswith(b"\xef\xbb\xbf"), f"{script.name} 带 BOM，shebang 会失效")
            self.assertTrue(
                head.startswith(b"#!/bin/bash"),
                f"{script.name} 首行必须是 #!/bin/bash",
            )

    def test_wizard_json_is_lf_and_parsable(self):
        for wiz in sorted((FPK / "wizard").iterdir()):
            if not wiz.is_file():
                continue
            raw = wiz.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"wizard/{wiz.name} 含 CRLF")
            data = json.loads(raw.decode("utf-8"))
            self.assertIsInstance(data, list, f"wizard/{wiz.name} 必须是数组")

    def test_manifest_is_lf(self):
        raw = (FPK / "manifest").read_bytes()
        self.assertNotIn(b"\r\n", raw, "manifest 含 CRLF")

    def test_build_script_normalizes_line_endings(self):
        """打包脚本必须自己做行尾归一，否则换台机器/换个人写脚本又会复发。"""
        text = (ROOT / "scripts" / "build-fpk.sh").read_text(encoding="utf-8")
        self.assertIn("s/\\r$//", text, "build-fpk.sh 缺少 CRLF→LF 归一化")
        self.assertIn("chmod 0755", text, "build-fpk.sh 缺少生命周期脚本可执行位修正")

    def test_desktop_icons_exist_and_match_root_icons(self):
        """0.2.0-35 桌面图标空白事故：ui/config 声明 images/icon_{0}.png，
        但同步源码到构建机时用了 --exclude='*.png'，小写图标被排除；根目录
        大写 ICON.PNG 因 Linux 大小写敏感幸存，于是「应用中心有图标、桌面格子空白」。
        这两个文件必须随包带上，且与根图标逐字节一致。
        """
        import hashlib

        pairs = (
            ("ICON.PNG", "icon_64.png", 64),
            ("ICON_256.PNG", "icon_256.png", 256),
        )
        for root_name, ui_name, size in pairs:
            root_bytes = (FPK / root_name).read_bytes()
            ui_file = FPK / "app" / "ui" / "images" / ui_name
            self.assertTrue(ui_file.is_file(), f"缺少 {ui_file.relative_to(ROOT)}")
            ui_bytes = ui_file.read_bytes()
            self.assertEqual(
                hashlib.sha256(root_bytes).hexdigest(),
                hashlib.sha256(ui_bytes).hexdigest(),
                f"{ui_name} 与 {root_name} 不是同一张图",
            )
            self.assertTrue(ui_bytes.startswith(b"\x89PNG\r\n\x1a\n"), f"{ui_name} 不是 PNG")
            self.assertEqual(
                int.from_bytes(ui_bytes[16:20], "big"), size,
                f"{ui_name} 宽度应为 {size}",
            )

    def test_build_script_verifies_desktop_icons(self):
        """打包脚本必须在打包前检查桌面图标，否则漏了也照样出包。"""
        text = (ROOT / "scripts" / "build-fpk.sh").read_text(encoding="utf-8")
        self.assertIn("icon_64.png", text, "build-fpk.sh 缺少 ui/images 图标校验")
        self.assertIn("icon_256.png", text, "build-fpk.sh 缺少 ui/images 图标校验")


if __name__ == "__main__":
    unittest.main()


class DependencyLockTest(unittest.TestCase):
    """0.2.0-36：传递依赖也要锁 hash，且 Dockerfile 必须真的用 lock。"""

    def test_lock_has_hashes_for_all_packages(self):
        lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
        self.assertIn("--hash=sha256:", lock, "lock 必须带 sha256")
        # 顶层包名（行首非空白、后面跟 ==）
        pkgs = [
            ln.split("==")[0]
            for ln in lock.splitlines()
            if ln and not ln[0].isspace() and not ln.startswith("#") and "==" in ln
        ]
        self.assertGreaterEqual(len(pkgs), 15, f"传递依赖太少：{pkgs}")
        for name in ("fastapi", "pydantic", "playwright", "uvicorn", "httpx", "tzdata"):
            self.assertIn(name, pkgs, f"lock 缺少直接依赖 {name}")
        # 每个包块都要有 hash（不能只锁顶层、传递依赖裸奔）
        blocks = lock.split("\n\n")
        for b in blocks:
            first = next((l for l in b.splitlines() if l and not l.startswith("#")), "")
            if "==" in first and not first.startswith("    "):
                self.assertIn("--hash=sha256:", b, f"{first} 没有 hash")

    def test_dockerfile_installs_lock_with_require_hashes(self):
        text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY requirements.lock", text, "Dockerfile 未 COPY lock")
        self.assertIn("--require-hashes", text, "未启用 hash 校验")
        self.assertIn("-r /app/requirements.lock", text, "未从 lock 安装")
        self.assertNotIn("-r /app/requirements.txt", text, "不能退回无 hash 的 txt")

    def test_in_and_txt_and_lock_versions_agree(self):
        import re

        def direct(path):
            out = {}
            for ln in (ROOT / path).read_text(encoding="utf-8").splitlines():
                m = re.match(r"^([a-zA-Z0-9_.-]+)==([0-9][^\s\\]*)", ln)
                if m:
                    out[m.group(1)] = m.group(2)
            return out

        src, txt, lock = direct("requirements.in"), direct("requirements.txt"), direct("requirements.lock")
        self.assertEqual(src, txt, "requirements.in 与 requirements.txt 不一致")
        for name, ver in src.items():
            self.assertEqual(lock.get(name), ver, f"lock 中 {name} 版本与 in 不一致")
