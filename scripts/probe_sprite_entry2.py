# -*- coding: utf-8 -*-
"""合养精灵/火星入口探针 v2：补查 v1 没覆盖的三个面。

v1 结论：私信浮层 / 聊天窗正文 / 首页三处关键词 0 命中。
v2 补查：
  A) 会话列表火花角标（🔥N）点击 → App 里合养入口常挂在火花详情
  B) 聊天窗头部深 dump（v1 选择器漏了头部）+ 头部火花数点击
  C) 输入区表情面板（火花表情 / 「点亮火花解锁玩法」可能在这）
  D) 左侧「小游戏」导航 → 世界广场/火星 可能藏在游戏 hub

**只读纪律**：只点导航/开关类元素（角标、菜单、表情按钮、导航项）；
出现「邀请 / 确认 / 同意 / 领取 / 喂养 / 投喂」类按钮只记录不点击。

用法（容器内）：
    PYTHONPATH=/app python /tmp/probe_sprite2.py \
        --account douyin-aff1b259 --friend '丶许诺' --out /tmp/sprite_probe2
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
            "解锁玩法", "世界广场", "点亮火花", "装扮")
# 记录但绝不点击的按钮词（出现即证明入口存在）
DANGER_WORDS = ("邀请", "确认", "同意", "领取", "喂养", "投喂", "立即")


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
      e2e: el.getAttribute ? (el.getAttribute('data-e2e') || '') : '',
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

# 危险按钮盘点：出现只记录
DANGER_JS = """(words) => {
  const out = [];
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  for (const el of document.querySelectorAll('button, [role="button"], div, span')) {
    const t = norm(el.innerText || '');
    if (!t || t.length > 24) continue;
    for (const w of words) {
      if (t.includes(w)) {
        out.push({
          word: w, text: t.slice(0, 40),
          cls: norm(el.className && el.className.toString ? el.className.toString() : '').slice(0, 80),
          visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
        });
        break;
      }
    }
    if (out.length >= 30) break;
  }
  return out;
}"""

# 聊天头部深 dump：v1 漏掉的区域
HEADER_JS = """() => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const dlg = document.querySelector('[data-e2e="im-dialog"]');
  if (!dlg) return { found: false };
  // 头部候选：ChatHeader / title 链
  const titleEl = [...dlg.querySelectorAll('[class*="ChatHeader"][class*="title"]')].pop()
      || dlg.querySelector('[class*="ChatHeader"]')
      || dlg.querySelector('[class*="TitleBar"]');
  const chain = [];
  let p = titleEl;
  for (let i = 0; i < 6 && p; i++) {
    chain.push({ tag: p.tagName.toLowerCase(), cls: norm(p.className && p.className.toString ? p.className.toString() : '').slice(0, 100) });
    p = p.parentElement;
  }
  // 头部容器里所有可点/带数字/带火元素
  const headerRoot = (titleEl && titleEl.closest('[class*="ChatHeader"]')) || titleEl;
  const items = [];
  if (headerRoot) {
    for (const el of headerRoot.querySelectorAll('*')) {
      const t = norm(el.innerText || '');
      const info = {
        tag: el.tagName.toLowerCase(),
        cls: norm(el.className && el.className.toString ? el.className.toString() : '').slice(0, 90),
        e2e: el.getAttribute('data-e2e') || '',
        aria: el.getAttribute('aria-label') || '',
        text: t.slice(0, 60),
        visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
      };
      const isNum = /^\\d{1,6}$/.test(t);
      const isBtn = el.tagName === 'BUTTON' || el.getAttribute('role') === 'button';
      const clsHot = /more|setting|streak|fire|spark|pet|info|menu|btn|icon/i.test(info.cls);
      if (isNum || isBtn || clsHot || info.e2e || info.aria) items.push(info);
      if (items.length >= 50) break;
    }
  }
  return {
    found: true,
    header_text: headerRoot ? norm(headerRoot.innerText || '').slice(0, 200) : '',
    title_chain: chain,
    items,
    header_html: headerRoot ? headerRoot.outerHTML.slice(0, 3500) : '',
  };
}"""


def _js_click(page, expr: str) -> bool:
    try:
        return bool(page.evaluate(expr))
    except Exception as exc:  # noqa: BLE001
        _log("点击失败", type(exc).__name__, str(exc)[:120])
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", required=True)
    ap.add_argument("--friend", required=True)
    ap.add_argument("--out", default="/tmp/sprite_probe2")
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

            # ---------- A) 会话列表火花角标点击 ----------
            def step_a():
                # 找带数字角标的行：优先目标好友，其次任意行
                found = page.evaluate("""(friend) => {
                  const rows = [...document.querySelectorAll('[data-e2e="conversation-item"]')];
                  const pick = rows.find(r => (r.innerText||'').includes(friend)) || rows[0];
                  if (!pick) return null;
                  const cands = [...pick.querySelectorAll('*')].filter(el => {
                    const t = (el.innerText||'').trim();
                    return /^\\d{1,6}$/.test(t) && (el.offsetWidth || el.offsetHeight);
                  });
                  if (!cands.length) return null;
                  const el = cands[cands.length - 1];
                  el.click();
                  return { row: (pick.innerText||'').replace(/\\s+/g,' ').slice(0,60),
                           badge: (el.innerText||'').trim() };
                }""", args.friend)
                report["list_badge_click"] = found
                _log("列表角标点击:", found)
                if not found:
                    return
                page.wait_for_timeout(3500)
                report["list_badge_url"] = page.url
                report["list_badge_hits"] = page.evaluate(SEARCH_JS, list(KEYWORDS))
                report["list_badge_danger"] = page.evaluate(DANGER_JS, list(DANGER_WORDS))
                _log("角标后命中:", len(report["list_badge_hits"]),
                     "危险按钮:", len(report["list_badge_danger"]))
                _shot(ctx, page, os.path.join(args.out, "10_list_badge.png"))
                # 收尾：Esc 关可能弹出的面板，必要时重开浮层
                page.keyboard.press("Escape")
                page.wait_for_timeout(800)

            step("A_列表火花角标", step_a)

            # 浮层可能被关掉，确认还在；不在就重开
            if not page.evaluate("() => !!document.querySelector('[data-e2e=\"im-dialog\"]')"):
                st2 = c.open_im(page, block_images=False)
                _log("浮层被关，重开:", st2.state)
                page.wait_for_timeout(1500)

            # ---------- 打开目标会话 ----------
            def step_open():
                row, name = c.find_conversation(page, args.friend, max_scrolls=6)
                if row is None:
                    raise RuntimeError("找不到目标会话")
                if not c._open_chat(page, row, name):
                    raise RuntimeError("开聊天窗失败")
                page.wait_for_timeout(2500)
                report["chat_opened"] = True

            step("打开会话", step_open)

            # ---------- B) 聊天头部深 dump + 头部火花数点击 ----------
            def step_b():
                dump = page.evaluate(HEADER_JS)
                report["chat_header"] = dump
                _log("头部:", dump.get("header_text", "")[:80],
                     "items:", len(dump.get("items", [])))
                _shot(ctx, page, os.path.join(args.out, "11_chat_header.png"))
                # 点头部数字（火花数）——导航类，安全
                clicked = page.evaluate("""() => {
                  const dlg = document.querySelector('[data-e2e="im-dialog"]');
                  if (!dlg) return null;
                  const nums = [...dlg.querySelectorAll('*')].filter(el => {
                    const t = (el.innerText||'').trim();
                    return /^\\d{1,6}$/.test(t) && (el.offsetWidth || el.offsetHeight)
                        && el.childElementCount === 0;
                  });
                  if (!nums.length) return null;
                  const el = nums[0];
                  const label = (el.parentElement ? el.parentElement.innerText : el.innerText).replace(/\\s+/g,' ').slice(0,60);
                  el.click();
                  return label;
                }""")
                report["header_num_click"] = clicked
                _log("头部数字点击:", clicked)
                if clicked:
                    page.wait_for_timeout(3500)
                    report["header_num_url"] = page.url
                    report["header_num_hits"] = page.evaluate(SEARCH_JS, list(KEYWORDS))
                    report["header_num_danger"] = page.evaluate(DANGER_JS, list(DANGER_WORDS))
                    _log("头部数字后命中:", len(report["header_num_hits"]),
                         "危险按钮:", len(report["header_num_danger"]))
                    _shot(ctx, page, os.path.join(args.out, "12_header_panel.png"))
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(800)

            step("B_聊天头部", step_b)

            # ---------- C) 表情面板 ----------
            def step_c():
                # 输入工具栏的表情按钮：semi-upload 同级的图标，按 class/aria 找
                clicked = page.evaluate("""() => {
                  const dlg = document.querySelector('[data-e2e="im-dialog"]');
                  if (!dlg) return null;
                  const cands = [...dlg.querySelectorAll('[class*="emoji" i], [class*="sticker" i], [class*="Emoji"], [aria-label*="表情"]')];
                  const el = cands.find(e => e.offsetWidth || e.offsetHeight);
                  if (!el) return null;
                  const label = (el.getAttribute('aria-label') || el.getAttribute('title') || el.className || '').toString().slice(0,60);
                  el.click();
                  return label;
                }""")
                report["emoji_click"] = clicked
                _log("表情按钮点击:", clicked)
                if clicked:
                    page.wait_for_timeout(3000)
                    report["emoji_hits"] = page.evaluate(SEARCH_JS, list(KEYWORDS))
                    report["emoji_danger"] = page.evaluate(DANGER_JS, list(DANGER_WORDS))
                    # 面板里搜「火」相关贴纸名
                    report["emoji_fire"] = page.evaluate("""() => {
                      const norm = (s) => (s||'').replace(/\\s+/g,' ').trim();
                      const out = [];
                      for (const el of document.querySelectorAll('*')) {
                        const t = norm(el.innerText || el.getAttribute('title') || el.getAttribute('aria-label') || '');
                        if (t && t.length < 30 && /火|焰|flame/i.test(t)
                            && (el.offsetWidth || el.offsetHeight)) {
                          out.push(t);
                          if (out.length >= 20) break;
                        }
                      }
                      return [...new Set(out)];
                    }""")
                    _log("表情面板命中:", len(report["emoji_hits"]),
                         "火相关:", report.get("emoji_fire"))
                    _shot(ctx, page, os.path.join(args.out, "13_emoji_panel.png"))
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(600)

            step("C_表情面板", step_c)

            # ---------- D) 小游戏导航 → 世界广场/火星 ----------
            def step_d():
                page2 = ctx.new_page()
                c.block_resources(page2, images=True, third_party_docs=False)
                page2.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=45000)
                page2.wait_for_timeout(5000)
                clicked = page2.evaluate("""() => {
                  const el = [...document.querySelectorAll('a, div, span, li')]
                    .find(e => e.childElementCount <= 3
                        && (e.innerText || '').trim() === '小游戏'
                        && (e.offsetWidth || e.offsetHeight));
                  if (!el) return false;
                  (el.closest('a') || el).click();
                  return true;
                }""")
                report["game_nav_click"] = clicked
                _log("小游戏导航点击:", clicked)
                page2.wait_for_timeout(6000)
                report["game_url"] = page2.url
                report["game_hits"] = page2.evaluate(SEARCH_JS, list(KEYWORDS))
                report["game_danger"] = page2.evaluate(DANGER_JS, list(DANGER_WORDS))
                _log("小游戏页:", page2.url, "命中:", len(report["game_hits"]))
                _shot(ctx, page2, os.path.join(args.out, "14_game_hub.png"))
                page2.close()

            step("D_小游戏导航", step_d)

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
