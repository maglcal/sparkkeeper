import os, sys, json
sys.path.insert(0, "app")
from core.douyin.session import ENGINE, open_browser

BATTERY = """() => {
  const r = {};
  const t = (name, fn) => { try { r[name] = fn(); } catch (e) { r[name] = 'THROW:' + e.name; } };
  t('sendBeacon', () => typeof navigator.sendBeacon);
  t('sw.getRegistration', () => typeof navigator.serviceWorker?.getRegistration);
  t('sw.register', () => typeof navigator.serviceWorker?.register);
  t('WebSocket', () => typeof WebSocket);
  t('WebAssembly', () => typeof WebAssembly);
  t('crypto.subtle', () => typeof crypto?.subtle?.digest);
  t('PerformanceObserver', () => typeof PerformanceObserver);
  t('ResizeObserver', () => typeof ResizeObserver);
  t('MutationObserver', () => typeof MutationObserver);
  t('IntersectionObserver', () => typeof IntersectionObserver);
  t('navigator.connection', () => typeof navigator.connection);
  t('navigator.storage.estimate', () => typeof navigator.storage?.estimate);
  t('indexedDB.open', () => typeof indexedDB?.open);
  t('Notification', () => typeof Notification);
  t('Worker', () => typeof Worker);
  t('SharedWorker', () => typeof SharedWorker);
  t('MediaSource', () => typeof MediaSource);
  t('WebGL2', () => { const c=document.createElement('canvas'); return typeof c.getContext('webgl2'); });
  t('OffscreenCanvas', () => typeof OffscreenCanvas);
  t('requestIdleCallback', () => typeof requestIdleCallback);
  t('matchMedia', () => typeof matchMedia);
  t('Intl.DateTimeFormat.resolved', () => Intl.DateTimeFormat().resolvedOptions().timeZone);
  t('Function.toString native', () => Function.prototype.toString.call(Function.prototype).includes('[native code]'));
  t('Error.stack', () => typeof new Error().stack);
  t('performance.timeOrigin', () => typeof performance.timeOrigin);
  t('structuredClone', () => typeof structuredClone);
  t('queueMicrotask', () => typeof queueMicrotask);
  t('BroadcastChannel', () => typeof BroadcastChannel);
  t('Canvas 2d measureText', () => { const c=document.createElement('canvas').getContext('2d'); return typeof c?.measureText; });
  return r;
}"""

with open_browser("obscura-probe", headless=False, wait=0) as ctx:
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto("https://www.douyin.com/jingxuan", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)
    result = page.evaluate(BATTERY)

print(f"ENGINE={ENGINE}")
print(json.dumps(result, ensure_ascii=False, indent=1))
with open(f"local-test/obscura-shots/api_battery_{ENGINE}.json", "w", encoding="utf-8") as f:
    json.dump(result, f, ensure_ascii=False, indent=1)
