"""版本号一致性：镜像内的 app/VERSION 必须与 fpk/manifest 的 version 同值。

两处各写一份是刻意的——fpk 侧给应用中心看，镜像侧给统计上报与前端展示用；
但一旦漂移，统计里的版本分布就全错，所以用测试钉住。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _manifest_version() -> str:
    text = (ROOT / "fpk" / "manifest").read_text(encoding="utf-8")
    m = re.search(r"^version\s*=\s*(\S+)", text, re.M)
    return m.group(1) if m else ""


class TestVersion(unittest.TestCase):
    def test_app_version_matches_manifest(self):
        app_version = (ROOT / "app" / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(app_version, _manifest_version())

    def test_version_is_plain_semver(self):
        app_version = (ROOT / "app" / "VERSION").read_text(encoding="utf-8").strip()
        self.assertRegex(app_version, r"^\d+\.\d+\.\d+([.-][0-9A-Za-z.-]+)?$")


if __name__ == "__main__":
    unittest.main()
