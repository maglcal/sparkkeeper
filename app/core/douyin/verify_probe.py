"""二次验证页面的现场勘验。

为什么要这个模块：验证页的文案和结构在不同账号、不同灰度版本之间差异很大，
靠猜文案写选择器已经连续失败三轮（「双重验证」「手机短信验证」「接收短信验证码」
都对不上真实页面）。与其再猜，不如把进入验证态那一刻的页面原样存下来：
真实 URL、有没有新标签页、shadow DOM 里的节点、所有可点元素与输入框的坐标。

产出三个文件（落在 QR_DIR 下，token 区分会话）：
- verify-<tag>-<token>.json  结构化快照，改代码时照这个写选择器
- verify-<tag>-<token>.html  各 <article> 的 outerHTML，看层级用
- verify-<tag>-<token>.png   截图，人眼核对用

只在进入验证态时存一次，几十 KB，正常流程无感。
"""
from __future__ import annotations

import base64
import json
import time
from pathlib import Path

from utils.logging import get_logger

log = get_logger("douyin.verify")

# 穿透 shadow DOM 收集节点。抖音登录组件是自定义元素，querySelectorAll('body *')
# 进不去它的 shadowRoot，而 locator 能进——所以 dump 必须自己递归。
_COLLECT_JS = r"""
() => {
  const out = {
    url: location.href,
    title: document.title,
    readyState: document.readyState,
    viewport: {w: innerWidth, h: innerHeight},
    bodyText: ((document.body && document.body.innerText) || '').slice(0, 8000),
    nodes: [], inputs: [], frames: [], articles: [],
  };

  const LIMIT = 1500;
  const TEXT_TAGS = new Set(['BUTTON', 'A', 'LI', 'LABEL', 'ARTICLE', 'SPAN', 'DIV', 'P', 'H1', 'H2', 'H3', 'H4']);

  function visible(e, r, st) {
    return r.width >= 4 && r.height >= 4 &&
      st.visibility !== 'hidden' && st.display !== 'none' &&
      parseFloat(st.opacity || '1') > 0.02;
  }

  function walk(root, depth) {
    // 抖音的 DOM 层数很深，登录/验证组件又在 shadow root 里再套几层，
    // 14 层不够用（实测 dump 出来看不到验证组件），放宽到 40。
    if (!root || depth > 40 || out.nodes.length > LIMIT) return;
    let els;
    try { els = root.querySelectorAll('*'); } catch (e) { return; }
    for (const e of els) {
      if (out.nodes.length > LIMIT) return;
      const tag = e.tagName;
      if (!tag || tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' ||
          tag === 'META' || tag === 'LINK' || tag === 'HEAD') continue;
      let r, st;
      try { r = e.getBoundingClientRect(); st = getComputedStyle(e); } catch (e) { continue; }
      const vis = visible(e, r, st);
      const txt = (e.textContent || '').replace(/\s+/g, ' ').trim();
      const role = e.getAttribute('role') || '';
      const box = {
        x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2),
        w: Math.round(r.width), h: Math.round(r.height),
      };

      if (vis && (TEXT_TAGS.has(tag) || role) && txt.length <= 80) {
        out.nodes.push(Object.assign({
          tag: tag, depth: depth, t: txt.slice(0, 80),
          cls: String(e.className || '').slice(0, 100), id: e.id || '',
          role: role, kids: e.childElementCount, shadow: !!e.shadowRoot,
          dataE2e: e.getAttribute('data-e2e') || '',
        }, box));
      }
      if (tag === 'INPUT' || tag === 'TEXTAREA') {
        out.inputs.push(Object.assign({
          tag: tag, type: e.type || '', ph: e.placeholder || '',
          name: e.name || '', id: e.id || '',
          aria: e.getAttribute('aria-label') || '', vis: vis,
        }, box));
      }
      if (tag === 'IFRAME') {
        out.frames.push(Object.assign({ src: String(e.src || '').slice(0, 300), vis: vis }, box));
      }
      if (tag === 'ARTICLE' && vis) {
        out.articles.push({
          text: txt.slice(0, 1500),
          html: (e.outerHTML || '').slice(0, 30000),
        });
      }
      if (e.shadowRoot) walk(e.shadowRoot, depth + 1);
    }
  }

  walk(document.body, 0);
  return out;
}
"""


def collect(page) -> dict:
    """抓一份当前页面快照；任何异常都不抛出，返回尽量多的信息。"""
    snap: dict = {"taken_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        snap.update(page.evaluate(_COLLECT_JS) or {})
    except Exception as exc:  # noqa: BLE001
        snap["error"] = f"{type(exc).__name__}: {exc}"
        try:
            snap["bodyText"] = page.evaluate("() => document.body ? document.body.innerText.slice(0,6000) : ''")
        except Exception:  # noqa: BLE001
            pass

    # iframe 的正文页面内 JS 取不到，用 Playwright 的 frame 遍历补上
    frames = []
    try:
        for f in page.frames:
            if f == page.main_frame:
                continue
            item = {"url": f.url}
            try:
                item["text"] = (f.evaluate("() => document.body ? document.body.innerText.slice(0,2000) : ''") or "")
            except Exception:  # noqa: BLE001
                pass
            frames.append(item)
    except Exception:  # noqa: BLE001
        pass
    snap["frameTexts"] = frames
    return snap


def save(page, out_dir: Path, tag: str, token: str) -> Path | None:
    """存快照三件套，返回 json 路径。失败只记日志，不影响登录主流程。"""
    out_dir = Path(out_dir)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001
        pass
    stem = f"verify-{tag}-{token}"

    snap = collect(page)
    try:
        snap["pagesInContext"] = [
            {"url": p.url, "closed": p.is_closed()}
            for p in page.context.pages
        ]
    except Exception:  # noqa: BLE001
        pass

    json_path = out_dir / f"{stem}.json"
    try:
        json_path.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        log.warning("验证页快照写入失败：%s", exc)
        return None

    # article 单独存 html，方便直接看层级
    try:
        arts = snap.get("articles") or []
        if arts:
            html = "\n\n<!-- ===== article ===== -->\n\n".join(a.get("html", "") for a in arts)
            (out_dir / f"{stem}.html").write_text(html, encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

    # 截图走 CDP：page.screenshot 会等 document.fonts.ready，抖音上必超时
    try:
        cdp = page.context.new_cdp_session(page)
        data = cdp.send("Page.captureScreenshot", {"format": "png"})
        (out_dir / f"{stem}.png").write_bytes(base64.b64decode(data["data"]))
        try:
            cdp.detach()
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        log.debug("验证页截图失败：%s", type(exc).__name__)

    log.info(
        "验证页快照已保存 %s（节点 %d、输入框 %d、iframe %d、article %d）",
        json_path, len(snap.get("nodes") or []), len(snap.get("inputs") or []),
        len(snap.get("frames") or []), len(snap.get("articles") or []),
    )
    return json_path


def summarize(snap: dict) -> str:
    """把快照压成几行可读文本，直接进日志。"""
    lines = [f"url={snap.get('url', '')!r} title={snap.get('title', '')!r}"]
    arts = snap.get("articles") or []
    for i, a in enumerate(arts[:3]):
        lines.append(f"article[{i}]: {(a.get('text') or '')[:300]!r}")
    nodes = snap.get("nodes") or []
    clickables = [
        n for n in nodes
        if n.get("tag") in ("BUTTON", "A", "LI", "LABEL") or n.get("role") in ("button", "link", "option", "menuitem")
        or "cursor:pointer" in ""
    ]
    for n in clickables[:20]:
        lines.append(
            f"可点 {n.get('tag')} role={n.get('role')} cls={n.get('cls', '')[:40]!r} "
            f"text={n.get('t', '')[:40]!r} @({n.get('x')},{n.get('y')}) {n.get('w')}x{n.get('h')}"
        )
    return "\n".join(lines)
