# 上架截图：PC 1920x1080 / 手机 375x812@2x(750x1624) / 平板 800x600@2x(1600x1200)
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path(__file__).resolve().parents[1] / "store-listing"
OUT.mkdir(exist_ok=True)
URL = "http://127.0.0.1:8796/static/index.html"
VIEWS = ["overview", "streaks", "settings", "history", "about"]
SIZES = {
    "": {"width": 1920, "height": 1080, "dsf": 1},   # PC
    "m": {"width": 375, "height": 812, "dsf": 2},    # 手机 → 750x1624
    "t": {"width": 800, "height": 600, "dsf": 2},    # 平板 → 1600x1200
}

with sync_playwright() as p:
    b = p.chromium.launch()
    for prefix, size in SIZES.items():
        pg = b.new_page(viewport={"width": size["width"], "height": size["height"]},
                        device_scale_factor=size["dsf"])
        pg.goto(URL, wait_until="networkidle")
        pg.wait_for_timeout(1000)
        for i, view in enumerate(VIEWS, 1):
            pg.evaluate(
                f"document.querySelector('.nav-item[data-view=\"{view}\"]').click()")
            pg.wait_for_timeout(1600)
            name = f"{prefix}{i:02d}-{view}.png" if prefix else f"{i:02d}-{view}.png"
            pg.screenshot(path=str(OUT / name))
            print("saved", name)
        pg.close()
    b.close()
print("done")
