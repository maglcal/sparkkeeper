# -*- coding: utf-8 -*-
"""合养精灵（喂养）/ 火星入口只读探针：网页版抖音到底有没有这些入口。

用途：在容器里带真实登录态打开私信，搜索「合养精灵 / 小火人 / 火星 / 喂养」
等关键词在 DOM 中的出现位置，dump 聊天窗按钮清单，截图取证。
**只读**：只打开会话与页面，不点击任何互动按钮、不发消息、不做领取。

用法（容器内）：
    PYTHONPATH=/app python /tmp/probe_sprite_entry.py \
        --account douyin-aff1b259 --friend '丶许诺' --out /tmp/sprite_probe

退出码：
    0  探针跑完（无论有无入口，报告在 stdout JSON 里）
    1  登录态不可用 / 基础链路失败
    2  运行异常
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time

sys.path.insert(0, "/app")

KEYWORDS = ("合养", "精灵", "小火人", "火星", "喂养", "世界广场", "投喂")


def _log(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def _shot(ctx, page, path: str) -> str:
    """CDP 截图：page.screenshot 会等 document.fonts.ready，抖音页面实测 30s 超时。"""
    try:
        cdp = ctx.new_cdp_session(page)
        data = cdp.send("Page.captureScreenshot", {"format": "png"})
        with open(path, "wb") as f:
            f.write(base64.b64decode(data["data"]))
        _log("截图", path, os.path.getsize(path), "bytes")
        return path
    except Exception as exc:  # noqa: BLE001
        _log("截图失败", type(exc).__name__, str(exc)[:160])
        return ""


# 全页关键词搜索：文本节点 + 常见属性（aria-label/title/data-e2e/alt/placeholder）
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
      aria: el.getAttribute ? (el.getAttribute('aria-label') || '') : '',
      text: norm(txt || (el.innerText || '')).slice(0, 160),
    });
  };
  // 1) 文本节点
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
  // 2) 属性
  const attrs = ['aria-label', 'title', 'data-e2e', 'alt', 'placeholder'];
  for (const el of document.querySelectorAll('*')) {
    for (const a of attrs) {
      const v = el.getAttribute && el.getAttribute(a);
      if (!v) continue;
      for (const kw of kws) {
        if (v.includes(kw)) { push(kw, 'attr:' + a, el, v); break; }
      }
    }
  }
  return hits;
}"""

# 聊天窗按钮清单：输入区工具栏 + 头部的可点元素
CHAT_DUMP_JS = """() => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const dlg = document.querySelector('[data-e2e="im-dialog"]');
  const root = dlg || document;
  const sel = 'button, [role="button"], [data-e2e], [class*="sendBar"], [class*="toolbar"], [class*="Toolbar"]';
  const seen = new Set();
  const out = [];
  for (const el of root.querySelectorAll(sel)) {
    const info = {
      tag: el.tagName.toLowerCase(),
      e2e: el.getAttribute('data-e2e') || '',
      aria: el.getAttribute('aria-label') || '',
      title: el.getAttribute('title') || '',
      cls: norm(el.className && el.className.toString ? el.className.toString() : '').slice(0, 100),
      text: norm(el.innerText || '').slice(0, 60),
      visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
    };
    const key = [info.e2e, info.aria, info.title, info.cls, info.text].join('|');
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(info);
    if (out.length >= 80) break;
  }
  const canvases = [...document.querySelectorAll('canvas')].map(c => ({
    w: c.width, h: c.height,
    cls: norm(c.className).slice(0, 80),
    visible: !!(c.offsetWidth || c.offsetHeight || c.getClientRects().length),
  }));
  return {
    dialog_found: !!dlg,
    buttons: out,
    canvas_count: canvases.length,
    canvases: canvases.slice(0, 10),
    body_len: (document.body.innerText || '').length,
  };
}"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", required=True)
    ap.add_argument("--friend", required=True, help="会话好友昵称（配置里的 label）")
    ap.add_argument("--out", default="/tmp/sprite_probe")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    report: dict = {"keywords": list(KEYWORDS), "steps": []}

    from core.douyin import client as c
    from core.douyin.session import open_browser

    try:
        with open_browser(args.account, timeout_ms=45000, wait=None) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(45000)

            # 1) 打开私信浮层（复用生产链路）
            st = c.open_im(page, block_images=False)
            report["login_state"] = st.state
            report["login_detail"] = st.detail
            _log("open_im:", st.state, st.detail[:120])
            if st.state != "logged_in":
                _shot(ctx, page, os.path.join(args.out, "01_im_fail.png"))
                print(json.dumps(report, ensure_ascii=False))
                return 1
            page.wait_for_timeout(1500)
            _shot(ctx, page, os.path.join(args.out, "01_im_overlay.png"))

            # 2) 浮层全文搜索（列表页也可能挂着入口）
            overlay_hits = page.evaluate(SEARCH_JS, list(KEYWORDS))
            report["overlay_hits"] = overlay_hits
            _log("浮层关键词命中:", len(overlay_hits))

            # 3) 打开会话（只读，复用发消息同款开窗链路）
            row, name = c.find_conversation(page, args.friend, max_scrolls=6)
            report["friend_found"] = row is not None
            report["friend_resolved"] = name
            _log("会话:", "找到" if row else "未找到", name)
            if row is not None:
                opened = c._open_chat(page, row, name)
                report["chat_opened"] = opened
                _log("开聊天窗:", opened)
                page.wait_for_timeout(2500)

                # 4) 聊天窗按钮清单 + canvas（小火人 3D 形象载体）+ 关键词
                dump = page.evaluate(CHAT_DUMP_JS)
                report["chat"] = dump
                chat_hits = page.evaluate(SEARCH_JS, list(KEYWORDS))
                report["chat_hits"] = chat_hits
                _log("聊天窗按钮:", len(dump.get("buttons", [])),
                     "canvas:", dump.get("canvas_count"),
                     "关键词命中:", len(chat_hits))
                _shot(ctx, page, os.path.join(args.out, "02_chat.png"))

            # 5) 主站首页：找「世界广场 / 火星」导航入口
            try:
                page2 = ctx.new_page()
                c.block_resources(page2, images=True, third_party_docs=False)
                page2.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=45000)
                page2.wait_for_timeout(6000)
                home_hits = page2.evaluate(SEARCH_JS, list(KEYWORDS))
                report["home_hits"] = home_hits
                _log("首页关键词命中:", len(home_hits))
                _shot(ctx, page2, os.path.join(args.out, "03_home.png"))
                page2.close()
            except Exception as exc:  # noqa: BLE001
                report["home_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
                _log("首页检查失败:", report["home_error"])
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
