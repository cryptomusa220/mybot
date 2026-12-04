"""Channel Hub card images: the price card (emerald neon, red when the coin is down) and the flash-crash card.

Pure Pillow + numpy, no network. bot.py's own make_price_card is not touched; these are used only for Channel Hub posts.
"""
from __future__ import annotations

import io
import math
import random
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1600, 510
UP, DOWN = (0, 255, 110), (255, 52, 60)

THEMES = {
    "up": {"bg": ((2, 10, 12), (4, 32, 26), (2, 12, 16)), "glow": (0, 255, 140), "glow2": (0, 200, 255), "grid": (60, 255, 180),
           "bokeh": [(0, 255, 150), (0, 200, 255), (120, 255, 200)], "panel": (6, 22, 20), "brand": (190, 235, 220)},
    "down": {"bg": ((12, 3, 6), (44, 8, 16), (14, 4, 10)), "glow": (255, 40, 50), "glow2": (255, 120, 60), "grid": (255, 90, 100),
             "bokeh": [(255, 60, 70), (255, 130, 70), (255, 170, 160)], "panel": (26, 8, 12), "brand": (255, 205, 205)},
}


def font(size: int) -> Any:
    from matplotlib import font_manager
    try:
        path = font_manager.findfont(font_manager.FontProperties(family="DejaVu Sans", weight="bold"), fallback_to_default=True)
        return ImageFont.truetype(path, size)
    except Exception:  # noqa: BLE001
        try: return ImageFont.load_default(size=size)
        except TypeError: return ImageFont.load_default()


def _gradient(colors: tuple, angle: float = 0.5) -> Image.Image:
    y, x = np.mgrid[0:H, 0:W]
    t = x * math.cos(angle) + y * math.sin(angle)
    t = (t - t.min()) / (t.max() - t.min())
    c0, c1, c2 = (np.array(c, float) for c in colors)
    a, b = np.clip(t * 2, 0, 1)[..., None], np.clip(t * 2 - 1, 0, 1)[..., None]
    return Image.fromarray(((c0 + (c1 - c0) * a) * (1 - b) + c2 * b).astype("uint8")).convert("RGBA")


def _glow(img: Image.Image, xy: tuple, r: int, color: tuple, alpha: int) -> None:
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(layer).ellipse((xy[0] - r, xy[1] - r, xy[0] + r, xy[1] + r), fill=color + (alpha,))
    img.alpha_composite(layer.filter(ImageFilter.GaussianBlur(r * 0.55)))


def _grid(img: Image.Image, color: tuple, alpha: int, step: int = 64) -> None:
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0)); d = ImageDraw.Draw(layer)
    for x in range(0, W, step): d.line((x, 0, x, H), fill=color + (alpha,), width=1)
    for y in range(0, H, step): d.line((0, y, W, y), fill=color + (alpha,), width=1)
    mask = Image.new("L", (W, H), 0); ImageDraw.Draw(mask).ellipse((-300, -200, W + 300, H + 300), fill=255)
    layer.putalpha(Image.composite(layer.getchannel("A"), Image.new("L", (W, H), 0), mask.filter(ImageFilter.GaussianBlur(120))))
    img.alpha_composite(layer)


def _bokeh(img: Image.Image, seed: int, colors: list, n: int = 26) -> None:
    rnd = random.Random(seed); layer = Image.new("RGBA", (W, H), (0, 0, 0, 0)); d = ImageDraw.Draw(layer)
    for _ in range(n):
        x, y, s = rnd.randint(0, W), rnd.randint(0, H), rnd.randint(12, 60)
        d.ellipse((x - s, y - s, x + s, y + s), fill=rnd.choice(colors) + (rnd.randint(14, 40),))
    img.alpha_composite(layer.filter(ImageFilter.GaussianBlur(6)))


def _vignette(img: Image.Image, strength: int = 140) -> None:
    mask = Image.new("L", (W, H), 0); ImageDraw.Draw(mask).ellipse((-250, -220, W + 250, H + 250), fill=255)
    inv = Image.eval(mask.filter(ImageFilter.GaussianBlur(160)), lambda v: int((255 - v) * strength / 255))
    shade = Image.new("RGBA", (W, H), (0, 0, 0, 255)); shade.putalpha(inv); img.alpha_composite(shade)


def _background(theme: dict, seed: int) -> Image.Image:
    img = _gradient(theme["bg"])
    _glow(img, (170, 262), 330, theme["glow"], 70); _glow(img, (1400, 90), 260, theme["glow2"], 38)
    _grid(img, theme["grid"], 26); _bokeh(img, seed, theme["bokeh"]); _vignette(img)
    return img


def _centered_x(d: ImageDraw.ImageDraw, cx: float, text: str, fnt: Any, stroke: int = 0) -> tuple[float, float]:
    b = d.textbbox((0, 0), text, font=fnt, stroke_width=stroke)
    return cx - (b[2] - b[0]) / 2 - b[0], b[2] - b[0]


def _glow_text(img: Image.Image, xy: tuple, text: str, fnt: Any, fill: tuple, blur: int = 18) -> None:
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(layer).text(xy, text, font=fnt, fill=fill + (200,), stroke_width=3, stroke_fill=fill + (200,))
    img.alpha_composite(layer.filter(ImageFilter.GaussianBlur(blur)))
    ImageDraw.Draw(img).text(xy, text, font=fnt, fill=fill, stroke_width=2, stroke_fill=fill)


def _logo(img: Image.Image, base: str, logo_bytes: bytes | None, cx: int, cy: int, r: int, glow: tuple) -> None:
    """Coin logo: the real picture when we have it, else a clean ticker badge. No rings around it."""
    _glow(img, (cx, cy), int(r * 1.35), glow, 80)
    size = 2 * r
    if logo_bytes:
        try:
            pic = Image.open(io.BytesIO(logo_bytes)).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
            mask = Image.new("L", (size, size), 0); ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
            img.paste(pic, (cx - r, cy - r), mask); return
        except Exception:  # noqa: BLE001 - fall back to the drawn badge
            pass
    palette = {"BTC": ((255, 175, 40), (215, 120, 10)), "ETH": ((110, 120, 190), (70, 78, 150))}.get(base, ((90, 110, 150), (50, 60, 100)))
    badge = Image.new("RGBA", (size, size)); bd = ImageDraw.Draw(badge)
    for k in range(size):
        t = k / size; bd.line((0, k, size, k), fill=tuple(int(palette[0][j] + (palette[1][j] - palette[0][j]) * t) for j in range(3)) + (255,))
    mask = Image.new("L", (size, size), 0); ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    img.paste(badge, (cx - r, cy - r), mask)
    d = ImageDraw.Draw(img); d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(255, 240, 190, 255), width=6)
    if base == "ETH":
        d.polygon([(cx, cy - 78), (cx - 52, cy + 4), (cx, cy - 24), (cx + 52, cy + 4)], fill=(235, 237, 255, 255))
        d.polygon([(cx, cy + 80), (cx - 52, cy + 14), (cx, cy + 42), (cx + 52, cy + 14)], fill=(180, 185, 245, 255))
    elif base == "BTC":
        f = font(int(r * 1.05)); bb = d.textbbox((0, 0), "B", font=f); bw, bh = bb[2] - bb[0], bb[3] - bb[1]
        d.text((cx - bw / 2 - bb[0], cy - bh / 2 - bb[1]), "B", font=f, fill="white", stroke_width=2, stroke_fill="white")
        for dx in (-bw * 0.16, bw * 0.10):
            d.line((cx + dx, cy - bh / 2 - 18, cx + dx, cy - bh / 2 + 4), fill="white", width=8)
            d.line((cx + dx, cy + bh / 2 - 4, cx + dx, cy + bh / 2 + 18), fill="white", width=8)
    else:
        text = base[:4]; f = font(70 if len(text) <= 3 else 54); bb = d.textbbox((0, 0), text, font=f)
        d.text((cx - (bb[2] - bb[0]) / 2 - bb[0], cy - (bb[3] - bb[1]) / 2 - bb[1]), text, font=f, fill="white", stroke_width=2, stroke_fill="white")


def _panel(img: Image.Image, box: tuple, theme: dict, line: tuple) -> None:
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(layer).rounded_rectangle(box, radius=28, fill=theme["panel"] + (170,), outline=line + (90,), width=2)
    img.alpha_composite(layer)


def _candles(img: Image.Image, candles: list, x0: int, x1: int, y0: int, y1: int, line: tuple) -> None:
    last = [c for c in candles[-5:] if len(c) >= 5]
    if not last: return
    d = ImageDraw.Draw(img); lo, hi = min(float(c[3]) for c in last), max(float(c[2]) for c in last); span = max(hi - lo, 1e-12)
    top, bottom = y0 + 36, y1 - 36
    scale = lambda v: bottom - (float(v) - lo) / span * (bottom - top)  # noqa: E731
    step = (x1 - x0) / 5; body = int(step * 0.58)
    for k in range(1, 4): d.line((x0 - 8, y0 + k * (y1 - y0) / 4, x1 + 8, y0 + k * (y1 - y0) / 4), fill=line + (40,), width=1)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0)); ld = ImageDraw.Draw(layer)
    for i, c in enumerate(last):
        o, high, low, close = (float(v) for v in c[1:5]); cx = x0 + step * (i + 0.5); col = UP if close >= o else DOWN
        ld.line((cx, scale(high), cx, scale(low)), fill=col + (255,), width=4)
        a, b = sorted((scale(o), scale(close))); ld.rounded_rectangle((cx - body / 2, a, cx + body / 2, max(b, a + 4)), radius=4, fill=col + (255,))
    img.alpha_composite(layer.filter(ImageFilter.GaussianBlur(9))); img.alpha_composite(layer)


def _pill(img: Image.Image, cx: float, y: int, text: str, color: tuple) -> None:
    d = ImageDraw.Draw(img); f = font(40); b = d.textbbox((0, 0), text, font=f); w = b[2] - b[0] + 56
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(layer).rounded_rectangle((cx - w / 2, y, cx + w / 2, y + 64), radius=32, fill=color + (55,), outline=color + (230,), width=3)
    img.alpha_composite(layer); ImageDraw.Draw(img).text((cx - (b[2] - b[0]) / 2 - b[0], y + 7), text, font=f, fill=color)


def _price_text(price: float) -> str:
    if price >= 100: return f"${price:,.2f}".replace(".00", "") if price >= 1000 else f"${price:.2f}"
    return f"${price:.8f}".rstrip("0").rstrip(".")


def _out(img: Image.Image, base: str, kind: str) -> io.BytesIO:
    buf = io.BytesIO(); img.convert("RGB").save(buf, "PNG", optimize=True); buf.seek(0); buf.name = f"{base}_{kind}.png"; return buf


def make_price_card(symbol: str, name: str, price: float, change: float, candles: list[list[Any]], logo_bytes: bytes | None = None) -> io.BytesIO:
    """1600x510 card: logo left, name / price / change pill / brand in the middle, five candles right next to the price."""
    base = symbol.split("/")[0]; up = change >= 0; theme = THEMES["up" if up else "down"]; accent = UP if up else DOWN
    img = _background(theme, 3 if up else 5)
    _logo(img, base, logo_bytes, 168, 262, 128, theme["glow"])
    d = ImageDraw.Draw(img); cx = 770
    title = f"{name.title()} ({base})"; tf = font(58); x, _ = _centered_x(d, cx, title, tf); d.text((x, 40), title, font=tf, fill=(255, 255, 255))
    text = _price_text(price); size = 126
    while True:
        pf = font(size); x, pw = _centered_x(d, cx, text, pf, 2)
        if x + pw <= 1130 or size <= 80: break
        size -= 4
    _glow_text(img, (x, 138 + (126 - size) // 3), text, pf, accent)
    _pill(img, cx, 292, f"{'▲' if up else '▼'} {change:+.2f}%  24H", accent)
    d = ImageDraw.Draw(img); bf = font(40); bx, _ = _centered_x(d, cx, "CRYPTO AI MASTER", bf); d.text((bx, 388), "CRYPTO AI MASTER", font=bf, fill=theme["brand"])
    px0 = int(min(x + pw + 48, W - 340)); _panel(img, (px0 - 18, 112, px0 + 235 + 18, 398), theme, accent)
    _candles(img, candles, px0, px0 + 235, 112, 398, accent)
    return _out(img, base, "price")


def make_flash_card(symbol: str, name: str, price: float, change: float, candles: list[list[Any]], logo_bytes: bytes | None = None) -> io.BytesIO:
    """Red alert card: FLASH CRASH tag, huge -x.xx%, current price, falling mini chart from the recent candles."""
    base = symbol.split("/")[0]; theme = THEMES["down"]
    img = _background(theme, 9); _glow(img, (800, -60), 520, (255, 30, 30), 70)
    d = ImageDraw.Draw(img)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0)); ImageDraw.Draw(layer).rounded_rectangle((38, 36, 470, 100), radius=32, fill=DOWN + (235,)); img.alpha_composite(layer)
    ImageDraw.Draw(img).text((66, 44), "⚠ FLASH CRASH", font=font(40), fill="white")
    _logo(img, base, logo_bytes, 168, 268, 118, theme["glow"])
    d = ImageDraw.Draw(img); cx = 800
    sub = f"{name.title()} ({base})  •  24H"; sf = font(48); x, _ = _centered_x(d, cx, sub, sf); d.text((x, 52), sub, font=sf, fill=(235, 235, 240))
    big = f"{change:.2f}%"; bf = font(170); x, _ = _centered_x(d, cx, big, bf, 3); _glow_text(img, (x, 112), big, bf, DOWN, blur=22)
    d = ImageDraw.Draw(img); ptxt = _price_text(price); pf = font(70); x, _ = _centered_x(d, cx, ptxt, pf); d.text((x, 318), ptxt, font=pf, fill="white")
    bf2 = font(38); x, _ = _centered_x(d, cx, "CRYPTO AI MASTER", bf2); d.text((x, 432), "CRYPTO AI MASTER", font=bf2, fill=theme["brand"])
    closes = [float(c[4]) for c in candles if len(c) >= 5]
    if len(closes) >= 3:
        x0, x1, y0, y1 = 1170, 1540, 120, 390; lo, hi = min(closes), max(closes); span = max(hi - lo, 1e-12)
        xy = [(x0 + (x1 - x0) * i / (len(closes) - 1), y0 + (y1 - y0) * (1 - (v - lo) / span) * 0.85 + 12) for i, v in enumerate(closes)]
        layer = Image.new("RGBA", (W, H), (0, 0, 0, 0)); ld = ImageDraw.Draw(layer)
        ld.polygon(xy + [(x1, y1), (x0, y1)], fill=DOWN + (60,)); ld.line(xy, fill=DOWN + (255,), width=8, joint="curve")
        ex, ey = xy[-1]; ld.ellipse((ex - 14, ey - 14, ex + 14, ey + 14), fill=(255, 255, 255, 255), outline=DOWN + (255,), width=6)
        img.alpha_composite(layer.filter(ImageFilter.GaussianBlur(10))); img.alpha_composite(layer)
        ImageDraw.Draw(img).text((x0, y1 + 14), f"▼ last {max(1, len(closes) * 15 // 60)}h (15m)", font=font(30), fill=(255, 150, 150))
    return _out(img, base, "flash")
