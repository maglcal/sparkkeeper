"""火花状态页必须自带保存入口。

2026-12-05 现场：卡片文案让人「改完记得点『保存全部设置』」，可全站只有设置页有
这个按钮，用户在火花状态页勾完好友找不到落盘入口，只能自己猜着跳页。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "app" / "webui" / "static" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "app" / "webui" / "static" / "app.js").read_text(encoding="utf-8")


def _streaks_card() -> str:
    m = re.search(r'<section class="card" id="streaksCard".*?</section>', HTML, re.S)
    assert m, "找不到火花状态卡片"
    return m.group(0)


def test_streaks_card_has_its_own_save_button():
    card = _streaks_card()
    assert 'id="saveSettings2"' in card, "火花状态页必须自带保存按钮"
    assert "保存全部设置" in card


def test_streaks_note_points_to_button_on_same_page():
    card = _streaks_card()
    assert "同行的「保存全部设置」" in card, "文案要指向本页按钮，而不是别处"
    assert "上面的「续火花对象」" not in card, "跨页指引在这个页面上无法完成"


def test_save_button_reuses_save_all_settings():
    assert "$('#saveSettings2').addEventListener('click'" in JS
    assert "saveAllSettings('#saveSettings2', '#checkHint')" in JS, "两个入口必须共用同一套保存逻辑"


def test_success_hint_written_after_reload():
    body = re.search(r"async function saveAllSettings\(.*?\n\}", JS, re.S)
    assert body, "找不到 saveAllSettings"
    text = body.group(0)
    assert text.index("await loadSettings();") < text.index("`✓ ${r.note}`"), (
        "成功提示必须在 loadSettings 之后写入：loadSettings 会清空 #saveNote，顺序反了用户看不到反馈"
    )
