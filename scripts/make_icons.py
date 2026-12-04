#!/usr/bin/env python3
"""生成应用图标：液体玻璃质感 + 火焰 + 环形箭头。

视觉分层（由底到顶）：
  1. 背景：深空渐变 + 三处彩色光斑（大半径模糊）
  2. 玻璃球：外投影 → 半透明体 → 底部反光
  3. 内容：火焰（含发光）与环箭头，位于玻璃体内
  4. 玻璃面：顶部镜面高光、边缘折光环、斜向反射条
  5. 整体裁成圆角方块

4 倍超采样后缩放，保证 64px 下剪影仍清晰。
"""
from __future__ import annotations

import math
import os

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

S = 1024
CX, CY = S / 2, S / 2

OUT_DIRS = [
    ("fpk/ICON.PNG", 64),
    ("fpk/ICON_256.PNG", 256),
    ("fpk/app/ui/images/icon_64.png", 64),
    ("fpk/app/ui/images/icon_256.png", 256),
]


# ---------------------------------------------------------------- 基础工具

def lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def vertical_gradient(size, stops):
    w, h = size
    col = Image.new("RGB", (1, h))
    px = col.load()
    for y in range(h):
        t = y / max(1, h - 1)
        for i in range(len(stops) - 1):
            p0, c0 = stops[i]
            p1, c1 = stops[i + 1]
            if p0 <= t <= p1:
                k = 0 if p1 == p0 else (t - p0) / (p1 - p0)
                px[0, y] = lerp(c0, c1, k)
                break
        else:
            px[0, y] = stops[-1][1]
    return col.resize((w, h), Image.BILINEAR)


def radial_mask(cx, cy, radius, falloff=2.2, res=160):
    """径向衰减 alpha 图（低分辨率生成再放大，足够平滑）。"""
    img = Image.new("L", (res, res), 0)
    px = img.load()
    rcx, rcy, r = cx * res, cy * res, radius * res
    for y in range(res):
        for x in range(res):
            d = math.hypot(x - rcx, y - rcy) / max(r, 1e-6)
            px[x, y] = 0 if d >= 1 else int(255 * (1 - d) ** falloff)
    return img.resize((S, S), Image.BICUBIC)


def solid(color, alpha_mask):
    """纯色 + alpha mask → RGBA 图层。"""
    layer = Image.new("RGBA", (S, S), color + (255,))
    layer.putalpha(alpha_mask)
    return layer


def circle_mask(cx, cy, r, feather=2):
    m = Image.new("L", (S, S), 0)
    ImageDraw.Draw(m).ellipse([cx - r, cy - r, cx + r, cy + r], fill=255)
    return m.filter(ImageFilter.GaussianBlur(feather)) if feather else m


def ring_mask(cx, cy, r_out, r_in, feather=1):
    outer = circle_mask(cx, cy, r_out, 0)
    inner = circle_mask(cx, cy, r_in, 0)
    m = ImageChops.subtract(outer, inner)
    return m.filter(ImageFilter.GaussianBlur(feather)) if feather else m


def gradient_mask(stops, axis="y", lo=0.0, hi=1.0):
    """按纵向（或横向）位置生成 alpha 渐变 mask，范围 [lo, hi] 归一化。"""
    g = Image.new("L", (S, S), 0)
    px = g.load()
    span = max(1e-6, hi - lo)
    for i in range(S):
        t = (i / (S - 1) - lo) / span
        t = 0.0 if t < 0 else (1.0 if t > 1 else t)
        v = 0
        for k in range(len(stops) - 1):
            p0, a0 = stops[k]
            p1, a1 = stops[k + 1]
            if p0 <= t <= p1:
                f = 0 if p1 == p0 else (t - p0) / (p1 - p0)
                v = int(a0 + (a1 - a0) * f)
                break
        else:
            v = stops[-1][1]
        if axis == "y":
            ImageDraw.Draw(g).line([(0, i), (S, i)], fill=v)
        else:
            ImageDraw.Draw(g).line([(i, 0), (i, S)], fill=v)
    return g


# ------------------------------------------------- 实拍火苗素材（写实火焰）

FLAME_SRC = "assets/flame_src.png"


def load_flame_art(target_h, base_dir):
    """读取生成的火苗素材：清掉水印与背景残光，裁到包围盒，等比缩放到 target_h。

    返回 (RGB 图层, 亮度 L 图层, 对齐锚点)。黑色背景的部分被压成 0，后续用滤色
    (screen)叠加，火焰自然融进底板并透出玻璃质感。

    锚点是"亮部包围盒的中心"而不是整块包围盒中心——素材右侧带着一截飘散的光晕，
    按整块居中会把火苗本体带偏。
    """
    path = os.path.join(base_dir, FLAME_SRC)
    if not os.path.exists(path):
        return None, None, None

    img = Image.open(path).convert("RGB")
    arr = np.asarray(img).astype(np.float32)
    h, w, _ = arr.shape

    # 右下角模型水印直接抹黑；同时压掉四周的背景残光
    arr[int(h * 0.86):, int(w * 0.72):] = 0.0
    lum = arr.max(axis=2)
    floor = np.clip((lum - 11.0) / 30.0, 0.0, 1.0)[..., None]
    arr = arr * floor

    # 包围盒（留 4% 余量）
    ys, xs = np.nonzero(lum > 12)
    if len(ys) == 0:
        return None, None, None
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    pad_y = int((y1 - y0) * 0.04)
    pad_x = int((x1 - x0) * 0.04)
    y0, y1 = max(0, y0 - pad_y), min(h, y1 + pad_y)
    x0, x1 = max(0, x0 - pad_x), min(w, x1 + pad_x)

    # 亮部（火苗本体）在裁剪框内的水平中心
    strong_y, strong_x = np.nonzero(lum > 110)
    if len(strong_x):
        anchor_x_src = (strong_x.min() + strong_x.max()) / 2.0
    else:
        anchor_x_src = (x0 + x1) / 2.0

    crop = Image.fromarray(np.clip(arr[y0:y1, x0:x1], 0, 255).astype(np.uint8), "RGB")
    scale = target_h / crop.height
    size = (max(1, int(round(crop.width * scale))), max(1, int(round(crop.height * scale))))
    art = crop.resize(size, Image.LANCZOS)
    lum_img = art.convert("L").point(lambda v: min(255, int(v * 1.06)))
    anchor = ((anchor_x_src - x0) * scale, art.height / 2.0)
    return art, lum_img, anchor


def screen_layer(canvas: Image.Image, layer: Image.Image, pos) -> Image.Image:
    """滤色叠加：发光体与底板相乘相加，暗部不遮挡底板。"""
    base = canvas.convert("RGB")
    tmp = Image.new("RGB", base.size, (0, 0, 0))
    tmp.paste(layer, pos)
    out = ImageChops.screen(base, tmp).convert("RGBA")
    out.putalpha(canvas.getchannel("A"))
    return out


# ------------------------------------------------------- 写实火焰（噪声体渲染）

def _fbm(h, w, cells, octaves, seed, aspect=0.45, persistence=0.5):
    """各向异性分形噪声：aspect<1 让噪声沿竖直方向被拉长，像上升气流。"""
    total = np.zeros((h, w), np.float32)
    amp, norm = 1.0, 0.0
    for o in range(octaves):
        c = max(1, int(round(cells * (2 ** o))))
        cy_ = max(1, int(round(c * aspect)))
        rng = np.random.default_rng(seed + o * 7919)
        grid = (rng.random((cy_, c)) * 255).astype(np.uint8)
        img = Image.fromarray(grid).resize((w, h), Image.BILINEAR)
        total += amp * (np.asarray(img, np.float32) / 255.0)
        norm += amp
        amp *= persistence
    return total / norm


# 黑体辐射近似：暗红 → 橙 → 黄 → 白热
_FLAME_STOPS = [
    (0.00, (34, 3, 1)),
    (0.10, (92, 9, 2)),
    (0.22, (168, 26, 3)),
    (0.36, (224, 58, 5)),
    (0.50, (255, 100, 10)),
    (0.63, (255, 148, 26)),
    (0.76, (255, 196, 74)),
    (0.88, (255, 233, 148)),
    (1.00, (255, 253, 238)),
]
_STOP_X = [s[0] for s in _FLAME_STOPS]


def _colormap(t):
    """温度 0..1 → 黑体颜色（三个通道分别插值）。"""
    return [
        np.interp(t, _STOP_X, [s[1][k] for s in _FLAME_STOPS]).astype(np.float32)
        for k in range(3)
    ]


def render_flame(cx, y_top, y_base, half_w, seed=7):
    """体渲染一簇写实火焰，返回 (RGBA 图层, alpha 数组)。

    思路与真实火焰一致：
      · 轮廓由"包络宽度 × 距轴心距离"给出，底部圆口、中下部最宽、上部收尖
      · 分形噪声做横向位移扭曲（越靠上摆动越大），产生火舌摆动与撕裂
      · 亮度场近似沿视线方向的发光气体厚度积分（中心厚 → 中心热）
      · 温度决定颜色（黑体色带），顶部与边缘因冷却而变暗红
      · 根部叠一层蓝色预混焰
    """
    h = w = S
    Y, X = np.mgrid[0:h, 0:w].astype(np.float32)
    span = y_base - y_top

    v = (y_base - Y) / span              # 0 = 焰根, 1 = 焰尖
    vv = np.clip(v, 0.0, 1.0)

    # --- 轮廓包络：抖音火苗的形状——矮胖饱满，圆底、中下部最宽、向上收尖
    def _width(t):
        return np.power(np.clip(t + 0.20, 1e-3, None), 0.42) * np.power(np.clip(1.0 - t, 0.0, 1.0), 0.85)

    wv = _width(vv) / float(_width(np.array(0.20)))
    # 焰根以下用椭圆收口，避免生硬截断
    cap = np.where(v < 0, np.sqrt(np.clip(1.0 - (v / 0.24) ** 2, 0.0, 1.0)), 1.0)
    wv = wv * cap
    wv = np.where((v > 1.0) | (wv < 1e-4), 0.0, wv)

    # --- 焰体摆动（越靠上偏移越大，方向略偏右上）
    t = np.clip(v, 0.0, 1.3)
    shift = half_w * (0.42 * t ** 1.8 * np.sin(t * 2.5 + 0.50) + 0.16 * t ** 2.4)

    # --- 三层噪声：大尺度翻卷、中尺度湍流、细尺度撕裂
    n_low = _fbm(h, w, 3, 3, seed + 1, aspect=0.62)
    n_mid = _fbm(h, w, 18, 4, seed + 2, aspect=0.40)
    n_hi = _fbm(h, w, 40, 3, seed + 3, aspect=0.36)

    # --- 横向归一化坐标 + 噪声位移扭曲
    nx = (X - cx - shift) / np.maximum(half_w * wv, 1e-3)
    warp = (n_low - 0.5) * (0.55 + 1.55 * vv) * 1.70
    warp += (n_mid - 0.5) * (0.12 + 0.50 * vv)
    nx = nx + warp

    # --- 密度（沿视线方向的厚度近似）
    d = np.power(np.clip(1.0 - nx ** 2, 0.0, 1.0), 0.82)
    turb = 1.0 + 0.80 * (n_mid - 0.5) + 0.38 * (n_hi - 0.5)
    d = np.clip(d * turb, 0.0, 1.0)
    # 顶部让湍流把焰体撕成几条火舌
    tongue = 1.0 - np.clip((vv - 0.45) / 0.55, 0.0, 1.0) * np.clip(0.85 - n_low * 1.7, 0.0, 1.0) * 0.55
    d = d * tongue
    d = np.where(wv <= 0.0, 0.0, d)

    # 焰根（v<0）快速衰减：真实火焰底部是燃料区，最暗，不是亮白块
    root = np.clip(1.0 + v * 7.0, 0.0, 1.0)

    # --- 温度：中下部最热（亮白芯），焰根与焰尖都冷却
    cool = 0.55 + 0.45 * np.clip(vv / 0.22, 0.0, 1.0)
    temp = np.power(d, 1.0) * cool * (1.04 - 0.98 * vv ** 1.45)
    temp *= 0.92 + 0.30 * (n_mid - 0.5)
    temp += 0.40 * np.clip(d - 0.70, 0.0, 1.0) * np.clip(1.0 - vv * 2.2, 0.0, 1.0) \
        * np.clip(vv / 0.10, 0.0, 1.0)
    temp = np.clip(temp, 0.0, 1.0) * np.power(root, 0.6)

    # --- 不透明度
    a = np.clip(np.power(d, 0.95) * 1.75, 0.0, 1.0) * np.clip((1.0 - vv) / 0.07, 0.0, 1.0) ** 0.50
    # 焰尖撕裂：细噪声把顶部打出断续火舌
    tip = np.clip((vv - 0.42) / 0.58, 0.0, 1.0)
    tear = np.clip((n_hi - 0.24) / 0.46, 0.0, 1.0)
    a *= 1.0 - tip * (1.0 - tear) * 0.80
    a = np.clip(a * root, 0.0, 1.0)

    # --- 焰根极淡的冷色过渡（抖音火苗没有明显蓝焰）
    vb = np.clip((0.042 - vv) / 0.042, 0.0, 1.0) * root
    blue = vb * np.power(np.clip(1.0 - nx ** 2, 0.0, 1.0), 1.30) * 0.42

    r, g, b = _colormap(temp)
    r = r * (1 - blue) + 96 * blue
    g = g * (1 - blue) + 150 * blue
    b = b * (1 - blue) + 240 * blue
    # 冷色区自身也要发光
    a = np.clip(a + blue * 0.18, 0.0, 1.0)

    rgba = np.dstack([np.clip(r, 0, 255), np.clip(g, 0, 255),
                      np.clip(b, 0, 255), a * 255.0]).astype(np.uint8)
    return Image.fromarray(rgba, "RGBA"), a


# ---------------------------------------------------------------- 绘制

def build(base_dir: str) -> Image.Image:
    # 1) 背景：深空渐变
    canvas = vertical_gradient((S, S), [
        (0.0, (26, 22, 56)),
        (0.50, (38, 30, 82)),
        (1.0, (18, 16, 40)),
    ]).convert("RGBA")

    # 2) 彩色光斑（玻璃球外的环境光）
    for (gx, gy, gr, color, alpha) in [
        (0.74, 0.24, 0.46, (255, 126, 40), 118),
        (0.20, 0.76, 0.44, (126, 82, 255), 104),
        (0.16, 0.18, 0.30, (40, 210, 230), 76),
        (0.86, 0.82, 0.34, (255, 170, 70), 58),
    ]:
        m = radial_mask(gx, gy, gr, 2.4)
        m = m.point(lambda v, a=alpha: int(v * a / 255))
        canvas = Image.alpha_composite(canvas, solid(color, m))

    # 3) 玻璃球几何
    R = int(S * 0.316)

    # 3a) 外部投影（让玻璃"浮"起来）
    shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    sm = circle_mask(CX, CY + S * 0.028, R * 0.98, 0).point(lambda v: int(v * 0.55))
    shadow = Image.composite(Image.new("RGBA", (S, S), (8, 6, 24, 255)), shadow, sm)
    shadow = shadow.filter(ImageFilter.GaussianBlur(S * 0.045))
    canvas = Image.alpha_composite(canvas, shadow)

    # 3b) 玻璃体本体（薄一点，让里面的火焰透出来）
    body_alpha = ImageChops.multiply(
        circle_mask(CX, CY, R, 1),
        gradient_mask([(0.0, 16), (0.45, 6), (1.0, 13)], lo=0.18, hi=0.82),
    )
    canvas = Image.alpha_composite(canvas, solid((255, 255, 255), body_alpha))

    # 3c) 球内底部反光（玻璃厚度的暗示）
    bottom_glow = ImageChops.multiply(
        circle_mask(CX, CY, R, 1),
        gradient_mask([(0.0, 0), (0.72, 0), (0.92, 40), (1.0, 0)], lo=0.18, hi=0.82),
    )
    canvas = Image.alpha_composite(canvas, solid((255, 224, 190), bottom_glow))

    # 4) 写实火焰：先照亮玻璃内壁，再外发光，最后滤色叠焰体
    art, art_lum, _ = load_flame_art(int(S * 0.600), base_dir)
    if art is None:                       # 素材缺失时回退到程序化火焰
        flame, fa = render_flame(CX, S * 0.316, S * 0.692, S * 0.112)
        art = flame.convert("RGB")
        art_lum = Image.fromarray((np.clip(fa, 0, 1) * 255).astype(np.uint8), "L")

    pos = (int(CX - art.width / 2), int(CY + S * 0.280 - art.height))

    if os.environ.get("DUMP_FLAME"):
        prev = Image.new("RGBA", (S, S), (14, 12, 26, 255))
        prev.alpha_composite(art.convert("RGBA"))
        prev.resize((512, 512), Image.LANCZOS).save("tmp_flame.png")
        print("写入 tmp_flame.png（火焰图层预览）")

    # 4a) 火光把玻璃内壁染暖（真实火焰照度衰减）
    glow = Image.new("L", (S, S), 0)
    glow.paste(art_lum, pos)
    inner_light = glow.filter(ImageFilter.GaussianBlur(S * 0.078))
    inner_light = ImageChops.multiply(inner_light, circle_mask(CX, CY + S * 0.01, R * 1.02, 2))
    canvas = Image.alpha_composite(
        canvas, solid((255, 146, 58), inner_light.point(lambda v: int(v * 0.50))))

    # 4b) 焰体外发光（透过玻璃溢出一点点）
    halo = glow.filter(ImageFilter.GaussianBlur(S * 0.038))
    halo = ImageChops.multiply(halo, circle_mask(CX, CY, R * 1.10, S * 0.03))
    canvas = Image.alpha_composite(
        canvas, solid((255, 158, 62), halo.point(lambda v: int(v * 0.45))))

    # 4c) 焰体本体（滤色叠加，暗部自然融合）
    canvas = screen_layer(canvas, art, pos)

    # 5) 环箭头（玻璃管质感：主体半透明 + 上缘高光）
    ringR = int(S * 0.272)
    ringW = int(S * 0.023)
    layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    dl = ImageDraw.Draw(layer)
    dl.arc([CX - ringR, CY - ringR, CX + ringR, CY + ringR], start=297, end=269,
           fill=(255, 236, 198, 224), width=ringW)

    # 箭头
    a = math.radians(269)
    px_, py_ = CX + ringR * math.cos(a), CY + ringR * math.sin(a)
    tx, ty = -math.sin(a), math.cos(a)
    nx, ny = -ty, tx
    size = S * 0.042
    dl.polygon([
        (px_ + tx * size * 1.2, py_ + ty * size * 1.2),
        (px_ + nx * size * 0.95, py_ + ny * size * 0.95),
        (px_ - nx * size * 0.95, py_ - ny * size * 0.95),
    ], fill=(255, 240, 208, 246))
    canvas = Image.alpha_composite(canvas, layer)

    # 环的上缘镜面高光（只取环的上半段，细线）
    hl = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(hl).arc(
        [CX - ringR, CY - ringR, CX + ringR, CY + ringR],
        start=200, end=262, fill=(255, 255, 255, 165), width=max(2, ringW // 4))
    canvas = Image.alpha_composite(canvas, hl.filter(ImageFilter.GaussianBlur(2)))

    # 6) 玻璃面：顶部镜面高光（收在火焰尖之上，不压内容）
    spec = Image.new("L", (S, S), 0)
    ImageDraw.Draw(spec).ellipse(
        [CX - R * 0.78, CY - R * 0.97, CX + R * 0.78, CY - R * 0.60], fill=255)
    spec = spec.filter(ImageFilter.GaussianBlur(S * 0.046))
    spec = ImageChops.multiply(spec, circle_mask(CX, CY, R - 2, 0))
    spec = ImageChops.multiply(spec, gradient_mask([(0.0, 108), (0.50, 26), (1.0, 0)], lo=0.18, hi=0.82))
    canvas = Image.alpha_composite(canvas, solid((255, 255, 255), spec))

    # 7) 斜向反射条（玻璃镜面感的关键）
    streak = Image.new("L", (S, S), 0)
    ds = ImageDraw.Draw(streak)
    ds.polygon([
        (CX - R * 1.1, CY + R * 0.42),
        (CX - R * 0.30, CY - R * 0.95),
        (CX + R * 0.10, CY - R * 0.95),
        (CX - R * 0.70, CY + R * 0.42),
    ], fill=255)
    streak = streak.filter(ImageFilter.GaussianBlur(S * 0.028))
    streak = ImageChops.multiply(streak, circle_mask(CX, CY, R - 4, 0))
    streak = streak.point(lambda v: int(v * 0.18))
    canvas = Image.alpha_composite(canvas, solid((255, 255, 255), streak))

    # 8) 边缘折光环：上亮下暗，模拟玻璃厚度与折射
    rim_top = ImageChops.multiply(
        ring_mask(CX, CY, R, R - int(S * 0.014), 2),
        gradient_mask([(0.0, 0), (0.30, 190), (0.62, 60), (1.0, 0)], lo=0.18, hi=0.82),
    )
    canvas = Image.alpha_composite(canvas, solid((255, 255, 255), rim_top))

    rim_bottom = ImageChops.multiply(
        ring_mask(CX, CY, R, R - int(S * 0.012), 3),
        gradient_mask([(0.0, 0), (0.58, 0), (0.88, 150), (1.0, 46)], lo=0.18, hi=0.82),
    )
    canvas = Image.alpha_composite(canvas, solid((255, 206, 158), rim_bottom))

    # 9) 一点点内圈冷色折射（左侧青、右侧暖，压到极低）
    edge_cool = ImageChops.multiply(
        ring_mask(CX, CY, R - int(S * 0.006), R - int(S * 0.030), 5),
        gradient_mask([(0.0, 0), (0.25, 46), (0.55, 0), (1.0, 0)], axis="x"),
    )
    canvas = Image.alpha_composite(canvas, solid((150, 240, 255), edge_cool))

    # 10) 圆角方块裁切
    return _round(canvas)


def _round(canvas: Image.Image) -> Image.Image:
    rounded = Image.new("L", (S, S), 0)
    ImageDraw.Draw(rounded).rounded_rectangle(
        [0, 0, S - 1, S - 1], radius=int(S * 0.235), fill=255)
    final = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    final.paste(canvas, (0, 0))
    final.putalpha(rounded)
    return final


def _glass_face(canvas: Image.Image) -> Image.Image:
    """液态玻璃面：顶部大范围柔光 + 边缘折光，让图标本身像一块玻璃。"""
    gloss = Image.new("L", (S, S), 0)
    ImageDraw.Draw(gloss).ellipse(
        [-S * 0.25, -S * 0.62, S * 1.25, S * 0.40], fill=255)
    gloss = gloss.filter(ImageFilter.GaussianBlur(S * 0.085)).point(lambda v: int(v * 0.055))
    canvas = Image.alpha_composite(canvas, solid((255, 255, 255), gloss))

    rim = Image.new("L", (S, S), 0)
    ImageDraw.Draw(rim).rounded_rectangle(
        [3, 3, S - 4, S - 4], radius=int(S * 0.232),
        outline=255, width=max(3, int(S * 0.007)))
    rim = rim.filter(ImageFilter.GaussianBlur(S * 0.0035))
    rim = ImageChops.multiply(
        rim, gradient_mask([(0.0, 30), (0.20, 78), (0.60, 22), (1.0, 58)]))
    return Image.alpha_composite(canvas, solid((255, 255, 255), rim))


def _base_canvas() -> Image.Image:
    canvas = vertical_gradient((S, S), [
        (0.00, (26, 20, 34)),
        (0.52, (34, 25, 48)),
        (1.00, (15, 12, 22)),
    ]).convert("RGBA")
    for (gx, gy, gr, color, alpha) in [
        (0.50, 0.94, 0.40, (255, 118, 36), 96),
        (0.50, 0.62, 0.36, (255, 92, 30), 34),
        (0.16, 0.12, 0.40, (86, 76, 212), 52),
    ]:
        m = radial_mask(gx, gy, gr, 2.4).point(lambda v, a=alpha: int(v * a / 255))
        canvas = Image.alpha_composite(canvas, solid(color, m))
    return canvas


def _paste_flame(canvas, art, lum, anchor, cy_off=0.0, halo_alpha=0.46):
    pos = (int(CX - anchor[0]), int(CY + S * cy_off - anchor[1]))
    glow = Image.new("L", (S, S), 0)
    glow.paste(lum, pos)
    halo = glow.filter(ImageFilter.GaussianBlur(S * 0.048)).point(
        lambda v: int(v * halo_alpha))
    canvas = Image.alpha_composite(canvas, solid((255, 106, 34), halo))
    return screen_layer(canvas, art, pos)


def build_mark(base_dir: str) -> Image.Image:
    """方案 B：纯火苗构图（火苗就是唯一主体）。"""
    canvas = _base_canvas()
    art, lum, anchor = load_flame_art(int(S * 0.800), base_dir)
    canvas = _paste_flame(canvas, art, lum, anchor)
    return _round(_glass_face(canvas))


def build_seal(base_dir: str) -> Image.Image:
    """方案 C：火苗居中 + 循环玻璃环——火在烧、环在续，直接对应「续火花」。"""
    canvas = _base_canvas()

    R = int(S * 0.372)                       # 环半径
    W = max(4, int(S * 0.021))               # 环线宽
    START, END = 302, 262                    # 缺口在顶部，箭头落在末端
    box = [CX - R, CY - R, CX + R, CY + R]

    # 环自身的暖光（玻璃环发光，先铺一层环境光）
    ring_glow = ring_mask(CX, CY, R + W * 1.1, R - W * 1.1, 1)
    ring_glow = ring_glow.filter(ImageFilter.GaussianBlur(S * 0.020)).point(
        lambda v: int(v * 0.48))
    canvas = Image.alpha_composite(canvas, solid((255, 146, 66), ring_glow))

    # 火苗：严格按亮部重心居中
    art, lum, anchor = load_flame_art(int(S * 0.700), base_dir)
    canvas = _paste_flame(canvas, art, lum, anchor, cy_off=0.008, halo_alpha=0.44)
    canvas = _glass_face(canvas)

    # 环：分 52 段画成「从淡到亮」的拖尾——像火花一点点续上来，末端接箭头
    span = (END - START) % 360
    seg = 52

    # a) 管体暗底：给玻璃管一点凹陷的体积感
    shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).arc(box, start=START, end=END,
                               fill=(56, 38, 32, 88), width=W)
    canvas = Image.alpha_composite(
        canvas, shadow.filter(ImageFilter.GaussianBlur(S * 0.0022)))

    # b) 管体亮面：逐段透明度递增
    body = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    db = ImageDraw.Draw(body)
    for i in range(seg):
        a0 = (START + span * i / seg) % 360
        a1 = (START + span * (i + 1) / seg + 1.0) % 360
        alpha = int(42 + 180 * (i / (seg - 1)) ** 1.5)
        db.arc(box, start=a0, end=a1, fill=(255, 243, 222, alpha), width=int(W * 0.74))

    # c) 外发光：亮端更亮，形成"刚续上"的光
    canvas = Image.alpha_composite(
        canvas, body.filter(ImageFilter.GaussianBlur(S * 0.014)))
    canvas = Image.alpha_composite(canvas, body)

    # 环被火焰照亮的一段（下半圈偏暖），让环和火有交互
    warm = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(warm).arc(box, start=20, end=160, fill=(255, 150, 70, 96),
                             width=int(W * 0.72))
    canvas = Image.alpha_composite(canvas, warm.filter(ImageFilter.GaussianBlur(3)))

    # 箭头：沿顺时针切向接在最亮的末端
    a = math.radians(END)
    px_, py_ = CX + R * math.cos(a), CY + R * math.sin(a)
    tx, ty = -math.sin(a), math.cos(a)
    nx, ny = -ty, tx
    size = S * 0.026
    # 底边沿切向前移一点，和弧端留出自然的衔接
    ox, oy = px_ + tx * size * 0.55, py_ + ty * size * 0.55
    arrow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(arrow).polygon([
        (ox + tx * size * 1.15, oy + ty * size * 1.15),
        (ox + nx * size * 1.05, oy + ny * size * 1.05),
        (ox - nx * size * 1.05, oy - ny * size * 1.05),
    ], fill=(255, 246, 222, 244))
    canvas = Image.alpha_composite(canvas, arrow)

    return _round(canvas)


def main() -> None:
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    which = os.environ.get("VARIANT", "seal")

    if which == "both":                       # 只出对比图，不覆盖正式产物
        for name, fn in (("glass", build), ("mark", build_mark), ("seal", build_seal)):
            fn(base).resize((256, 256), Image.LANCZOS).save(
                os.path.join(base, f"tmp_icon_{name}.png"))
            print(f"写入 tmp_icon_{name}.png")
        return

    icon = {"mark": build_mark, "seal": build_seal}.get(which, build)(base)
    for rel, size in OUT_DIRS:
        path = os.path.join(base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        icon.resize((size, size), Image.LANCZOS).save(path, "PNG", optimize=True)
        print(f"写入 {rel} ({size}x{size})")


if __name__ == "__main__":
    main()
