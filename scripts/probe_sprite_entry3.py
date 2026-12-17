# -*- coding: utf-8 -*-
"""合养精灵/火星入口探针 v3：钉死最后三个面。

v1/v2 结论：浮层/聊天正文/首页/头部周边/小游戏 0 命中。
v3 精确补查（全部只读，危险按钮只记录不点）：
  A) 聊天头部「⋯」更多菜单（titleBarMoreIcon）→ App 里设置类入口常在这
  B) 输入工具栏表情按钮（v2 点错到气泡贴纸）→ 火花表情 / 解锁玩法触发点
  C) 会话列表火花角标（🔥N）→ 火花详情面板
纪律：出现「邀请/确认/同意/领取/喂养/投喂」只记录；每步后 Esc 收场，
浮层丢了就重开。

用法（容器内）：
    PYTHONPATH=/app python /tmp/probe_sprite3.py \
        --account douyin-aff1b259 --friend '丶许诺' --out /tmp/sprite_probe3
退出码：0 完成 / 1 登录失败 / 2 异常
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time

sys.path.insert(0, "/app")

KEYWORDS = ("合养", "精灵", "小火人", "火星", "喂养", "投喂",
            "解锁玩法", "世界广场", "点亮火花", "装扮", "邀请")
DANGER_WORDS = ("邀请", "确认", "同意", "领取", "喂养", "投喂", "立即", "去邀请")


def _log(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def _shot(ctx, page, path: str) -> str:
    try:
        cdp = ctx.new_cdp_session(page)
        data = cdp.send("Page.captureScreenshot", {"format": "png"})
        with open(path, "wb") as f:
            f.write(base64.b64decode(data["data"]))
        _log("截图", os.path.basename(path), os.path.getsize(path))
        return path
    except Exception as exc:  # noqa: BLE001
        _log("截图失败", type(exc).__name__, str(exc)[:120])
        return ""


SEARCH_JS = """(kws) => {
  const hits = [];
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const push = (kw, where, el, txt) => {
    if (hits.length >= 60) return;
    hits.push({
      kw, where,
      tag: el.tagName ? el.tagName.toLowerCase() : '',
      cls: norm(el.className && el.className.toString ? el.className.toString() : '').slice(0, 120),
      text: norm(txt || (el.innerText || '')).slice(0, 160),
    });
  };
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    const t = node.nodeValue || '';
    for (const kw of kws) {
      if (t.includes(kw)) {
        const el = node.parentElement;
        if (el) push(kw, 'text', el, el.innerText);
        break;
      }
    }
  }
  for (const el of document.querySelectorAll('*')) {
    for (const a of ['aria-label', 'title', 'data-e2e', 'alt', 'placeholder']) {
      const v = el.getAttribute && el.getAttribute(a);
      if (!v) continue;
      for (const kw of kws) {
        if (v.includes(kw)) { push(kw, 'attr:' + a, el, v); break; }
      }
    }
  }
  return hits;
}"""

DANGER_JS = """(words) => {
  const out = [];
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  for (const el of document.querySelectorAll('button, [role="button"], div, span, li')) {
    const t = norm(el.innerText || '');
    if (!t || t.length > 24) continue;
    if (!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)) continue;
    for (const w of words) {
      if (t.includes(w)) {
        out.push({ word: w, text: t.slice(0, 40),
                   cls: norm(el.className && el.className.toString ? el.className.toString() : '').slice(0, 80) });
        break;
      }
    }
    if (out.length >= 30) break;
  }
  return out;
}"""

# 输入工具栏盘点：msg-input 祖先链里找图标行
TOOLBAR_JS = """() => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const input = document.querySelector('[data-e2e="msg-input"]');
  if (!input) return { found: false };
  // 向上找包含 semi-upload 或多个可点图标的容器
  let bar = input;
  for (let i = 0; i < 5 && bar; i++) {
    const icons = bar.querySelectorAll('[class*="semi-upload"], [class*="emoji" i], [class*="Emoji"], [class*="Sticker"], svg');
    if (icons.length >= 2) break;
    bar = bar.parentElement;
  }
  if (!bar) return { found: false };
  const kids = [];
  for (const el of bar.querySelectorAll('*')) {
    const cls = norm(el.className && el.className.toString ? el.className.toString() : '');
    const info = {
      tag: el.tagName.toLowerCase(),
      cls: cls.slice(0, 90),
      aria: el.getAttribute('aria-label') || '',
      title: el.getAttribute('title') || '',
      visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
    };
    if (/emoji|sticker|face|smile|upload|send|image|file|plus/i.test(cls + info.aria + info.title)) kids.push(info);
    if (kids.length >= 30) break;
  }
  return { found: true, bar_cls: norm(bar.className && bar.className.toString ? bar.className.toString() : '').slice(0, 100), items: kids };
}"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", required=True)
    ap.add_argument("--friend", required=True)
    ap.add_argument("--out", default="/tmp/sprite_probe3")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    report: dict = {"keywords": list(KEYWORDS), "steps": []}

    def step(name, fn):
        try:
            fn()
            report["steps"].append({"name": name, "ok": True})
        except Exception as exc:  # noqa: BLE001
            report["steps"].append({"name": name, "ok": False,
                                    "err": f"{type(exc).__name__}: {str(exc)[:160]}"})
            _log("步骤失败:", name, report["steps"][-1]["err"])

    from core.douyin import client as c
    from core.douyin.session import open_browser

    def ensure_chat(page) -> bool:
        """确认浮层+目标聊天窗在，不在就重开。"""
        has_dlg = page.evaluate("() => !!document.querySelector('[data-e2e=\"im-dialog\"]')")
        has_input = page.evaluate("() => !!document.querySelector('[data-e2e=\"msg-input\"]')")
        if has_dlg and has_input:
            return True
        st = c.open_im(page, block_images=False)
        _log("重开浮层:", st.state)
        if st.state != "logged_in":
            return False
        page.wait_for_timeout(1500)
        row, name = c.find_conversation(page, args.friend, max_scrolls=6)
        if row is None:
            return False
        if not c._open_chat(page, row, name):
            return False
        page.wait_for_timeout(2200)
        return True

    try:
        with open_browser(args.account, timeout_ms=45000, wait=None) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(45000)

            st = c.open_im(page, block_images=False)
            report["login_state"] = st.state
            _log("open_im:", st.state)
            if st.state != "logged_in":
                print(json.dumps(report, ensure_ascii=False))
                return 1
            page.wait_for_timeout(1500)
            row, name = c.find_conversation(page, args.friend, max_scrolls=6)
            if row and c._open_chat(page, row, name):
                page.wait_for_timeout(2200)
                report["chat_opened"] = True

            # ---------- A) 聊天头部 ⋯ 更多菜单 ----------
            def step_a():
                if not ensure_chat(page):
                    raise RuntimeError("聊天窗不可用")
                # 头部容器盘点
                head = page.evaluate("""() => {
                  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                  const icon = document.querySelector('svg#ei-conversation-header-title-bar, [class*="titleBarMoreIcon"]');
                  const root = icon && (icon.closest('[class*="StackChatHeader"]') || icon.parentElement);
                  if (!root) return null;
                  return {
                    text: norm(root.innerText || '').slice(0, 200),
                    html: root.outerHTML.slice(0, 4000),
                  };
                }""")
                report["header3"] = head
                _log("头部文本:", (head or {}).get("text", "无")[:80])
                # 点 ⋯（svg 本身可点）
                clicked = page.evaluate("""() => {
                  const icon = document.querySelector('svg#ei-conversation-header-title-bar, [class*="titleBarMoreIcon"]');
                  if (!icon) return false;
                  (icon.closest('button, [role="button"]') || icon.parentElement || icon).click();
                  return true;
                }""")
                report["header_more_click"] = clicked
                _log("头部⋯点击:", clicked)
                if clicked:
                    page.wait_for_timeout(2500)
                    report["header_more_hits"] = page.evaluate(SEARCH_JS, list(KEYWORDS))
                    report["header_more_danger"] = page.evaluate(DANGER_JS, list(DANGER_WORDS))
                    report["header_more_text"] = page.evaluate(
                        "() => (document.body.innerText || '').replace(/\\s+/g,' ').slice(0, 600)")
                    _log("⋯菜单命中:", len(report["header_more_hits"]),
                         "危险按钮:", len(report["header_more_danger"]))
                    _shot(ctx, page, os.path.join(args.out, "20_header_more.png"))
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(800)

            step("A_头部更多菜单", step_a)

            # ---------- B) 输入工具栏表情按钮 ----------
            def step_b():
                if not ensure_chat(page):
                    raise RuntimeError("聊天窗不可用")
                bar = page.evaluate(TOOLBAR_JS)
                report["toolbar"] = bar
                _log("工具栏:", bar.get("bar_cls", "无"), "图标:", len(bar.get("items", [])))
                # 精确点输入栏 emoji：排除气泡内（msg-item-content 祖先）
                clicked = page.evaluate("""() => {
                  const input = document.querySelector('[data-e2e="msg-input"]');
                  if (!input) return null;
                  let bar = input;
                  for (let i = 0; i < 5 && bar; i++) {
                    const icons = bar.querySelectorAll('[class*="semi-upload"], [class*="emoji" i], [class*="Emoji"], [class*="Sticker"]');
                    if (icons.length >= 2) break;
                    bar = bar.parentElement;
                  }
                  if (!bar) return null;
                  const cands = [...bar.querySelectorAll('[class*="emoji" i], [class*="Emoji"], [class*="Sticker"], [aria-label*="表情"]')]
                    .filter(el => !el.closest('[data-e2e="msg-item-content"]')
                              && (el.offsetWidth || el.offsetHeight));
                  if (!cands.length) return null;
                  const el = cands[cands.length - 1];
                  const label = (el.getAttribute('aria-label') || el.getAttribute('title') || el.className || '').toString().slice(0, 80);
                  el.click();
                  return label;
                }""")
                report["input_emoji_click"] = clicked
                _log("输入栏表情点击:", clicked)
                if clicked:
                    page.wait_for_timeout(3000)
                    report["input_emoji_hits"] = page.evaluate(SEARCH_JS, list(KEYWORDS))
                    report["input_emoji_danger"] = page.evaluate(DANGER_JS, list(DANGER_WORDS))
                    # 面板内火系贴纸名
                    report["input_emoji_fire"] = page.evaluate("""() => {
                      const norm = (s) => (s||'').replace(/\\s+/g,' ').trim();
                      const out = [];
                      for (const el of document.querySelectorAll('*')) {
                        const t = norm(el.getAttribute('title') || el.getAttribute('aria-label') || el.innerText || '');
                        if (t && t.length < 30 && /火|焰|fire|flame/i.test(t)
                            && (el.offsetWidth || el.offsetHeight)) {
                          out.push(t);
                          if (out.length >= 25) break;
                        }
                      }
                      return [...new Set(out)];
                    }""")
                    _log("表情面板命中:", len(report["input_emoji_hits"]),
                         "火系:", report.get("input_emoji_fire"))
                    _shot(ctx, page, os.path.join(args.out, "21_input_emoji.png"))
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(600)

            step("B_输入栏表情", step_b)

            # ---------- C) 会话列表火花角标 ----------
            def step_c():
                # 先收起聊天，保证列表可见（浮层双栏，列表常驻左侧）
                cands = page.evaluate("""() => {
                  const rows = [...document.querySelectorAll('[data-e2e="conversation-item"]')];
                  const out = [];
                  for (const r of rows) {
                    const digits = [...r.querySelectorAll('*')].filter(el => {
                      const t = (el.innerText||'').trim();
                      return /^\\d{1,6}$/.test(t) && el.childElementCount === 0
                          && (el.offsetWidth || el.offsetHeight);
                    });
                    if (digits.length) {
                      out.push({ row: (r.innerText||'').replace(/\\s+/g,' ').slice(0, 50),
                                 badge: (digits[0].innerText||'').trim() });
                    }
                  }
                  return out.slice(0, 12);
                }""")
                report["badge_rows"] = cands
                _log("带角标的行:", json.dumps(cands, ensure_ascii=False)[:200])
                # 点第一行的角标（只读导航）
                clicked = page.evaluate("""() => {
                  const rows = [...document.querySelectorAll('[data-e2e="conversation-item"]')];
                  for (const r of rows) {
                    const digits = [...r.querySelectorAll('*')].filter(el => {
                      const t = (el.innerText||'').trim();
                      return /^\\d{1,6}$/.test(t) && el.childElementCount === 0
                          && (el.offsetWidth || el.offsetHeight);
                    });
                    if (digits.length) {
                      const label = (r.innerText||'').replace(/\\s+/g,' ').slice(0, 50);
                      digits[0].click();
                      return label;
                    }
                  }
                  return null;
                }""")
                report["badge_click"] = clicked
                _log("角标点击:", clicked)
                if clicked:
                    page.wait_for_timeout(3500)
                    report["badge_url"] = page.url
                    report["badge_hits"] = page.evaluate(SEARCH_JS, list(KEYWORDS))
                    report["badge_danger"] = page.evaluate(DANGER_JS, list(DANGER_WORDS))
                    _log("角标后命中:", len(report["badge_hits"]),
                         "危险按钮:", len(report["badge_danger"]),
                         "url:", report["badge_url"][:60])
                    _shot(ctx, page, os.path.join(args.out, "22_badge.png"))
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(800)

            step("C_列表火花角标", step_c)

    except Exception as exc:  # noqa: BLE001
        report["fatal"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        _log("探针异常:", report["fatal"])
        print(json.dumps(report, ensure_ascii=False))
        return 2

    report["shots"] = sorted(
        os.path.join(args.out, f) for f in os.listdir(args.out) if f.endswith(".png")
    )
    print("===REPORT===")
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
