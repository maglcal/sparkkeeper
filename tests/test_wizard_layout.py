"""安装/卸载向导的排版约束。

飞牛用户向导的 tips 只渲染纯文本、不解析换行，一整段长文案在窄弹窗里会挤成
一大坨且无法分段。因此约定：每个提示块只讲一件事，用「小标题：正文」开头，
靠多个 tips 之间的间距形成分层，避免退回成整段落。
"""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WIZARD_DIR = ROOT / "fpk" / "wizard"

MAX_LEN = 100  # 单块正文上限，超过就该拆


def _tips(name: str) -> list[dict]:
    data = json.loads((WIZARD_DIR / name).read_text(encoding="utf-8"))
    return [
        item
        for step in data
        for item in step["items"]
        if item.get("type") == "tips"
    ]


@pytest.mark.parametrize("name", ["install", "uninstall"])
def test_wizard_is_valid_json(name):
    data = json.loads((WIZARD_DIR / name).read_text(encoding="utf-8"))
    assert isinstance(data, list) and data, "向导必须是非空数组"
    assert all(step.get("stepTitle") and step.get("items") for step in data)


def test_install_tips_split_into_blocks():
    tips = _tips("install")
    assert len(tips) >= 3, "安装前必读应拆成多块，不要一整段"


@pytest.mark.parametrize("name", ["install", "uninstall"])
def test_tips_are_short_and_self_titled(name):
    for item in _tips(name):
        text = item["helpText"]
        assert "\n" not in text, f"tips 不解析换行，不应含换行符：{text[:20]}…"
        assert len(text) <= MAX_LEN, f"单块过长（{len(text)}字），应拆分：{text[:20]}…"
        head = text.split("：", 1)[0]
        assert "：" in text and len(head) <= 8, f"应以短小标题加全角冒号开头：{text[:20]}…"


def test_install_keeps_key_numbers():
    joined = "".join(item["helpText"] for item in _tips("install"))
    for must in ["1GB", "1.5GB", "4GB", "扫码登录"]:
        assert must in joined, f"安装前必读缺少关键信息：{must}"
