"""Multi-style postcard wrapper: photo -> front card + written back card.

The photo comes from the generator, the words from the LLM, this script puts
them on paper. All layouts are drawn from code, so every style is license-clean.

usage:
  python frame.py --photo a.png --place 摩洛哥·马拉喀什 --date 2026.12.13 \
                  --text "..." --sign 小满 --theme cream --outdir out
  python frame.py --list
"""
import argparse
import json
import os
import random
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent
FONT_DIR = HERE / "fonts"

# 包里自带文楷，任何平台都能落到它；Windows 字体只是可有可无的加分项
BUNDLED = "LXGWWenKai-Regular.ttf"
FONT_FALLBACK = {
    "hand": [BUNDLED, r"C:\Windows\Fonts\STKAITI.TTF", r"C:\Windows\Fonts\simkai.ttf"],
    "sans": ["NotoSansSC-Regular.otf", "NotoSansSC-Regular.ttf", BUNDLED, r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"],
    "serif": ["NotoSerifSC-Regular.otf", "NotoSerifSC-Regular.ttf", BUNDLED, r"C:\Windows\Fonts\STSONG.TTF", r"C:\Windows\Fonts\simsun.ttc"],
}

_cache = {}
_warned = set()


def font(role, size):
    key = (role, size)
    if key in _cache:
        return _cache[key]
    f = None
    for name in FONT_FALLBACK.get(role, []):
        cand = FONT_DIR / name if not os.path.isabs(name) else Path(name)
        if cand.exists():
            try:
                f = ImageFont.truetype(str(cand), size)
                break
            except OSError:
                continue
    if f is None:
        if role not in _warned:
            _warned.add(role)
            print(
                f"[frame] 警告：没有找到 {role} 可用的中文字体（{FONT_DIR / BUNDLED} 也缺失），"
                "文字会退化成无法显示中文的默认字体。",
                file=sys.stderr,
            )
        f = ImageFont.load_default()
    _cache[key] = f
    return f


# ---------------------------------------------------------------- primitives

def cover_crop(im, w, h):
    sw, sh = im.size
    scale = max(w / sw, h / sh)
    nw, nh = int(round(sw * scale)), int(round(sh * scale))
    im = im.resize((nw, nh), Image.LANCZOS)
    left, top = (nw - w) // 2, (nh - h) // 2
    return im.crop((left, top, left + w, top + h))


def noise(im, grain=12, alpha=0.35, tint=(255, 253, 247)):
    w, h = im.size
    n = Image.effect_noise((w, h), grain).convert("L").filter(ImageFilter.GaussianBlur(0.5))
    return Image.composite(Image.new("RGB", (w, h), tint), im, n.point(lambda v: int(v * alpha)))


def vignette(im, strength=0.16):
    w, h = im.size
    mask = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(mask)
    pad = int(min(w, h) * 0.06)
    d.ellipse((-pad, -pad, w + pad, h + pad), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(min(w, h) * 0.12))
    return Image.composite(im, Image.blend(im, Image.new("RGB", (w, h), (0, 0, 0)), strength), mask)


def paper(size, color, grain=14, alpha=0.55, tint=(255, 252, 245)):
    im = Image.new("RGB", size, color)
    n = Image.effect_noise(size, grain).convert("L").filter(ImageFilter.GaussianBlur(0.6))
    return Image.composite(Image.new("RGB", size, tint), im, n.point(lambda v: int(v * alpha)))


def tracked(draw_or_layer, text, xy, f, fill, tracking=0, layer=None):
    x, y = xy
    for ch in text:
        if layer is None:
            draw_or_layer.text((x, y), ch, font=f, fill=fill)
        else:
            draw_or_layer.text((x, y), ch, font=f, fill=fill)
        x += f.getlength(ch) + tracking


def wrap_chars(text, f, max_w):
    lines, cur = [], ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if f.getlength(cur + ch) > max_w and cur:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return lines


def jitter_char(layer, ch, xy, f, fill, rng, angle=1.4, dy=2.0):
    if ch.strip() == "":
        return
    box = int(f.size * 1.9)
    tile = Image.new("RGBA", (box, box), (0, 0, 0, 0))
    td = ImageDraw.Draw(tile)
    b = td.textbbox((0, 0), ch, font=f)
    tw, th = b[2] - b[0], b[3] - b[1]
    td.text(((box - tw) / 2 - b[0], (box - th) / 2 - b[1]), ch, font=f, fill=fill)
    tile = tile.rotate(rng.uniform(-angle, angle), resample=Image.BICUBIC, expand=False)
    layer.alpha_composite(tile, (int(xy[0] - box / 2), int(xy[1] - box / 2 + rng.uniform(-dy, dy))))


def write_block(card, text, xy, width, f, lh, color, rng, hand=True, bottom=None):
    layer = Image.new("RGBA", card.size, (0, 0, 0, 0))
    x0, y = xy
    for line in wrap_chars(text, f, width):
        x = x0 + (rng.uniform(-2, 6) if hand else 0)
        if hand:
            for ch in line:
                jitter_char(layer, ch, (x, y), f, color + (235,), rng)
                x += f.getlength(ch) + rng.uniform(-1.5, 2.5)
        else:
            d = ImageDraw.Draw(layer)
            d.text((x, y), line, font=f, fill=color + (255,))
        y += lh
        if bottom and y > bottom:
            break
    out = Image.alpha_composite(card.convert("RGBA"), layer).convert("RGB")
    return out, y


def tape(card, xy, size, angle, rng, color=(255, 248, 226, 170)):
    w, h = size
    im = Image.new("RGBA", (int(w * 1.4), int(h * 1.4)), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rectangle((int(w * 0.2), int(h * 0.2), int(w * 1.2), int(h * 1.2)), fill=color)
    d.rectangle((int(w * 0.2), int(h * 0.2), int(w * 1.2), int(h * 1.2)), outline=(210, 196, 165, 120), width=1)
    im = im.rotate(angle + rng.uniform(-1, 1), resample=Image.BICUBIC, expand=False)
    card.paste(im, (int(xy[0] - w * 0.7), int(xy[1] - h * 0.7)), im)


def airmail_ring(size, margin, band=26, c1=(196, 68, 60), c2=(44, 92, 154)):
    """red/blue diagonal stripes around the edge, classic par-avion look."""
    w, h = size
    stripes = Image.new("RGB", size, (250, 249, 245))
    d = ImageDraw.Draw(stripes)
    step = band * 2
    for x in range(-h, w + h, step):
        d.line((x, 0, x + h, h), fill=c1, width=band)
        d.line((x + band, 0, x + h + band, h), fill=c2, width=band)
    mask = Image.new("L", size, 0)
    md = ImageDraw.Draw(mask)
    md.rectangle((margin, margin, w - margin, h - margin), fill=255)
    inner = Image.new("L", size, 255)
    idr = ImageDraw.Draw(inner)
    idr.rectangle((margin + band, margin + band, w - margin - band, h - margin - band), fill=0)
    mask = Image.composite(inner, Image.new("L", size, 0), mask)
    ring = Image.new("RGB", size, (250, 249, 245))
    ring.paste(stripes, (0, 0), mask)
    return ring


def stamp_photo(photo, size, frame=(252, 250, 246), label=None):
    im = Image.new("RGB", size, frame)
    im.paste(cover_crop(photo, size[0] - 40, size[1] - 70), (20, 20))
    d = ImageDraw.Draw(im)
    d.rectangle((9, 9, size[0] - 9, size[1] - 9), outline=(214, 205, 190), width=3)
    if label:
        d.text((size[0] - 62, size[1] - 52), label, font=font("sans", 24), fill=(96, 92, 84))
    return im


def stamp_flat(size, color, value="80"):
    im = Image.new("RGB", size, color)
    d = ImageDraw.Draw(im)
    d.rectangle((12, 12, size[0] - 12, size[1] - 12), outline=(255, 255, 255), width=2)
    d.text((22, 26), value, font=font("sans", 46), fill=(255, 255, 255))
    d.text((22, size[1] - 40), "POST", font=font("sans", 16), fill=(235, 246, 252))
    d.line((22, size[1] - 52, size[0] - 22, size[1] - 52), fill=(235, 246, 252), width=1)
    return im


def stamp_classic(size, color=(44, 92, 154)):
    im = Image.new("RGB", size, (250, 249, 244))
    d = ImageDraw.Draw(im)
    d.rectangle((10, 10, size[0] - 10, size[1] - 10), outline=color, width=3)
    d.rectangle((18, 18, size[0] - 18, size[1] - 18), outline=color, width=1)
    d.text((26, 26), "PAR AVION", font=font("sans", 17), fill=color)
    # small plane silhouette
    cx, cy = size[0] * 0.5, size[1] * 0.52
    d.polygon([(cx - 56, cy), (cx + 10, cy - 10), (cx + 56, cy - 6), (cx + 56, cy + 6),
               (cx + 10, cy + 10), (cx - 56, cy)], fill=color)
    d.polygon([(cx - 6, cy - 10), (cx + 22, cy - 46), (cx + 34, cy - 44), (cx + 18, cy - 12)], fill=color)
    d.polygon([(cx - 6, cy + 10), (cx + 22, cy + 46), (cx + 34, cy + 44), (cx + 18, cy + 12)], fill=color)
    d.line((cx - 60, cy, cx - 74, cy), fill=color, width=3)
    d.text((size[0] - 58, size[1] - 50), "80", font=font("sans", 24), fill=color)
    return im


def postmark_circle(place, date, size=200, color=(70, 64, 56), role="serif"):
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse((4, 4, size - 4, size - 4), outline=color + (205,), width=3)
    d.ellipse((17, 17, size - 17, size - 17), outline=color + (135,), width=1)
    city = place.replace("·", "，").split("，")[0]
    s = 28
    f = font(role, s)
    while d.textlength(city, font=f) > size * 0.78 and s > 14:
        s -= 2
        f = font(role, s)
    for txt, s2, y in ((city, s, size * 0.30), (date.replace(".", " "), 20, size * 0.52), ("POST", 20, size * 0.68)):
        f2 = font(role, s2)
        d.text(((size - d.textlength(txt, font=f2)) / 2, y), txt, font=f2, fill=color + (215,))
    return im.rotate(-9, resample=Image.BICUBIC, expand=False)


def postmark_square(place, date, size=190, color=(46, 139, 192)):
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rectangle((4, 4, size - 4, size - 4), outline=color + (255,), width=3)
    d.rectangle((14, 14, size - 14, size - 14), outline=color + (120,), width=1)
    city = place.replace("·", "，").split("，")[0]
    s = 26
    f = font("sans", s)
    while d.textlength(city, font=f) > size * 0.78 and s > 13:
        s -= 2
        f = font("sans", s)
    for txt, s2, y in ((city, s, size * 0.30), (date.replace(".", ""), 18, size * 0.55), ("POST", 16, size * 0.72)):
        f2 = font("sans", s2)
        d.text(((size - d.textlength(txt, font=f2)) / 2, y), txt, font=f2, fill=color + (255,))
    return im.rotate(-4, resample=Image.BICUBIC, expand=False)


# ------------------------------------------------------------------- themes

THEMES = {}


def theme(**kw):
    def deco(fn):
        THEMES[kw["id"]] = dict(fn=fn, **kw)
        return fn

    return deco


def card_size(photo):
    return (1200, 1800) if photo.size[0] / photo.size[1] < 1 else (1800, 1200)


def geo(size):
    W, H = size
    if H > W:
        return dict(
            W=W, H=H, m=70, photo=(70, 62, W - 70, H - 210), cap_y=H - 120,
            body=(110, 500, W - 110, 1180), stamp=(W - 340, 96, 240, 290),
            pm=(W - 450, 280), addr=((140, W - 120), (1420, 1510, 1600)), rule_y=1300,
            divider=(W // 2, 84, W // 2, H - 90),
        )
    return dict(
        W=W, H=H, m=70, photo=(70, 62, W - 70, H - 200), cap_y=H - 112,
        body=(130, 300, 1020, 940), stamp=(W - 370, 110, 250, 300),
        pm=(W - 600, 300), addr=((1150, W - 80), (760, 856, 952)), rule_y=None,
        divider=(1080, 84, 1080, H - 90),
    )


@theme(id="cream", name="经典奶油纸", desc="米白纸、细线、照片邮票、手写体")
def cream(photo, meta, size):
    g = geo(size)
    W, H = size
    o = meta.get("opt", {})
    pc = o.get("paper", (246, 241, 231))
    ink = o.get("ink", (52, 48, 43))
    accent = o.get("accent", (120, 110, 96))
    rule = o.get("rule", tuple(int(c * 0.93) for c in pc))
    card = paper(size, pc)
    ph = cover_crop(photo, g["photo"][2] - g["photo"][0], g["photo"][3] - g["photo"][1])
    card.paste(ph, g["photo"][:2])
    d = ImageDraw.Draw(card)
    f = font("hand", 40)
    label = f"{meta['place']}   {meta['date']}"
    d.text(((W - d.textlength(label, font=f)) / 2, g["cap_y"]), label, font=f, fill=accent)
    d.line((g["m"], g["cap_y"] - 40, W - g["m"], g["cap_y"] - 40), fill=rule, width=2)
    front = vignette(card, 0.10)

    back = paper(size, pc)
    rb = random.Random(20261213)
    back.paste(stamp_photo(photo, (g["stamp"][2], g["stamp"][3]), label="80"), g["stamp"][:2])
    pm = postmark_circle(meta["place"], meta["date"], 200, ink)
    back.paste(pm, g["pm"], pm)
    d = ImageDraw.Draw(back)
    d.text((g["body"][0] + 10, 96), meta["place"], font=font("hand", 42), fill=accent)
    d.text((g["body"][0] + 10, 152), meta["date"].replace(".", " / "), font=font("hand", 28), fill=tuple(min(255, int(c * 1.25)) for c in accent))
    back, y = write_block(back, meta["text"], (g["body"][0], 300),
                          W // 2 - 80 - g["body"][0], font("hand", 44), 78, ink, rb,
                          bottom=g["body"][3])
    sx = g["body"][0] + rb.uniform(0, 40)
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    for ch in meta["sign_text"]:
        jitter_char(layer, ch, (sx, min(y + 40, g["body"][3] + 40)), font("hand", 46), ink + (228,), rb, 2.0)
        sx += font("hand", 46).getlength(ch) + 2
    back = Image.alpha_composite(back.convert("RGBA"), layer).convert("RGB")
    d = ImageDraw.Draw(back)
    d.line(g["divider"], fill=rule, width=3)
    for yy in g["addr"][1]:
        d.line((W // 2 + 50, yy, W - 90, yy), fill=rule, width=2)
    return front, vignette(noise(back), 0.16)


@theme(id="ba", name="蔚蓝档案蓝", desc="天空蓝、扁平直角、白框照片")
def ba(photo, meta, size):
    g = geo(size)
    W, H = size
    o = meta.get("opt", {})
    blue = o.get("blue", (46, 139, 192))
    deep = o.get("deep", (28, 96, 140))
    sky = o.get("sky", (126, 200, 235))
    ink = o.get("ink", (32, 46, 58))
    card = Image.new("RGB", (W, H), blue)
    d = ImageDraw.Draw(card)
    d.rectangle((0, 0, W, 14), fill=sky)
    pad = 26
    pr = g["photo"]
    ph = cover_crop(photo, pr[2] - pr[0] - pad * 2, pr[3] - pr[1] - pad * 2)
    card.paste(ph, (pr[0] + pad, pr[1] + pad))
    d.rectangle((pr[0], pr[1], pr[2], pr[3]), outline=(255, 255, 255), width=14)
    f = font("sans", 40)
    label = meta["place"]
    d.rectangle((pr[0], g["cap_y"] - 26, pr[0] + d.textlength(label, font=f) + 44, g["cap_y"] + 46), fill=(255, 255, 255))
    d.text((pr[0] + 22, g["cap_y"] - 12), label, font=f, fill=deep)
    fd = font("sans", 30)
    d.text((W - g["m"] - d.textlength(meta["date"], font=fd), g["cap_y"] - 2), meta["date"], font=fd, fill=(255, 255, 255))
    front = card

    back = Image.new("RGB", (W, H), o.get("back", (250, 251, 252)))
    d = ImageDraw.Draw(back)
    d.rectangle((0, 0, W, 150), fill=blue)
    d.rectangle((0, 150, W, 158), fill=sky)
    d.text((g["body"][0], 44), meta["place"], font=font("sans", 48), fill=(255, 255, 255))
    d.text((g["body"][0], 106), meta["date"], font=font("sans", 26), fill=(220, 240, 250))
    back.paste(stamp_flat((200, 240), deep, "80"), (W - 300, 180))
    pm = postmark_square(meta["place"], meta["date"], 170)
    back.paste(pm, (W - 520, 330), pm)
    body_y = g["body"][1] + 40
    back, y = write_block(back, meta["text"], (g["body"][0], body_y),
                          g["body"][2] - g["body"][0], font("sans", 44), 78, ink, random.Random(1),
                          hand=False, bottom=g["body"][3])
    d = ImageDraw.Draw(back)
    d.text((g["body"][0], min(y + 30, g["body"][3] + 30)), meta["sign_text"], font=font("sans", 40), fill=(28, 96, 140))
    d.rectangle((g["body"][0], 1040, W - g["body"][0], 1046), fill=sky)
    for yy in (1140, 1232, 1324):
        d.rectangle((W // 2 + 60, yy, W - 90, yy + 3), fill=(200, 215, 225))
    return front, back


@theme(id="airmail", name="复古航空信", desc="红蓝斜纹边、PAR AVION 邮票、蓝墨手写")
def airmail(photo, meta, size):
    g = geo(size)
    W, H = size
    o = meta.get("opt", {})
    c1 = o.get("c1", (196, 68, 60))
    c2 = o.get("c2", (44, 92, 154))
    ink = o.get("ink", (34, 62, 110))
    base = airmail_ring((W, H), 34, c1=c1, c2=c2)
    d = ImageDraw.Draw(base)
    pr = g["photo"]
    ph = cover_crop(photo, pr[2] - pr[0], pr[3] - pr[1])
    base.paste(ph, pr[:2])
    d.rectangle(pr, outline=(250, 249, 245), width=12)
    f = font("serif", 38)
    label = f"{meta['place']}  ·  {meta['date']}"
    d.text(((W - d.textlength(label, font=f)) / 2, g["cap_y"]), label, font=f, fill=(60, 56, 50))
    front = vignette(base, 0.10)

    back = airmail_ring((W, H), 34, c1=c1, c2=c2)
    rb = random.Random(7)
    d = ImageDraw.Draw(back)
    back.paste(stamp_classic((230, 280), c2), (W - 330, 118))
    pm = postmark_circle(meta["place"], meta["date"], 190, c2)
    back.paste(pm, (W - 560, 330), pm)
    d.text((g["body"][0], 96), meta["place"], font=font("serif", 40), fill=c2)
    d.text((g["body"][0], 150), meta["date"], font=font("serif", 26), fill=(110, 120, 134))
    back, y = write_block(back, meta["text"], (g["body"][0], 270),
                          W // 2 - 80 - g["body"][0], font("hand", 44), 78, ink, rb,
                          bottom=g["body"][3])
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    sx = g["body"][0] + 20
    for ch in meta["sign_text"]:
        jitter_char(layer, ch, (sx, min(y + 34, g["body"][3] + 34)), font("hand", 48), ink + (230,), rb, 1.8)
        sx += font("hand", 48).getlength(ch) + 2
    back = Image.alpha_composite(back.convert("RGBA"), layer).convert("RGB")
    d = ImageDraw.Draw(back)
    d.line(g["divider"], fill=c2, width=2)
    for yy in g["addr"][1]:
        d.line((W // 2 + 50, yy, W - 90, yy), fill=(180, 190, 200), width=2)
    return front, vignette(noise(back, 10, 0.25), 0.14)


@theme(id="polaroid", name="拍立得", desc="白框相纸、纸胶带、手写日期")
def polaroid(photo, meta, size):
    g = geo(size)
    W, H = size
    rb = random.Random(3)
    o = meta.get("opt", {})
    bg = o.get("bg", (238, 233, 222))
    ink = o.get("ink", (56, 52, 46))
    card = paper(size, bg, 10, 0.5)
    pw, phh = g["photo"][2] - g["photo"][0] - 60, g["photo"][3] - g["photo"][1] - 120
    inner = Image.new("RGB", (pw + 40, phh + 130), (252, 251, 247))
    inner.paste(cover_crop(photo, pw, phh), (20, 20))
    d = ImageDraw.Draw(inner)
    f = font("hand", 34)
    cap = f"{meta['place']} · {meta['date']}"
    d.text(((pw + 40 - d.textlength(cap, font=f)) / 2, phh + 52), cap, font=f, fill=tuple(int(c * 1.65) if c * 1.65 < 255 else 200 for c in bg))
    rot = inner.rotate(-1.6, resample=Image.BICUBIC, expand=True, fillcolor=bg)
    card.paste(rot, (int((W - rot.size[0]) / 2), int(g["photo"][1] + 40)))
    tape(card, (g["photo"][0] + 40, g["photo"][1] + 40), (120, 40), -8, rb)
    tape(card, (g["photo"][2] - 60, g["photo"][1] + 40), (120, 40), 6, rb)
    front = vignette(card, 0.14)

    back = paper(size, bg, 10, 0.5)
    back.paste(stamp_photo(photo, (g["stamp"][2] - 30, g["stamp"][3] - 30), label=None), (g["stamp"][0] + 20, 120))
    pm = postmark_circle(meta["place"], meta["date"], 180, ink, "hand")
    back.paste(pm, (g["pm"][0] + 60, 320), pm)
    d = ImageDraw.Draw(back)
    d.text((g["body"][0], 100), meta["place"], font=font("hand", 40), fill=ink)
    d.text((g["body"][0], 154), meta["date"], font=font("hand", 26), fill=tuple(min(255, int(c * 1.7)) for c in ink))
    back, y = write_block(back, meta["text"], (g["body"][0], g["body"][1] + 40),
                          g["body"][2] - g["body"][0], font("hand", 54), 92, ink, rb,
                          bottom=g["body"][3])
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    sx = g["body"][0] + 40
    for ch in meta["sign_text"]:
        jitter_char(layer, ch, (sx, min(y + 40, g["body"][3] + 40)), font("hand", 48), ink + (225,), rb, 2.2)
        sx += font("hand", 48).getlength(ch) + 2
    back = Image.alpha_composite(back.convert("RGBA"), layer).convert("RGB")
    d = ImageDraw.Draw(back)
    for yy in g["addr"][1]:
        for x in range(g["addr"][0][0], g["addr"][0][1], 18):
            d.line((x, yy, x + 8, yy), fill=(200, 190, 172), width=2)
    return front, vignette(noise(back, 10, 0.35), 0.16)


@theme(id="kraft", name="手账牛皮纸", desc="牛皮纸、票根、虚线、纸胶带")
def kraft(photo, meta, size):
    g = geo(size)
    W, H = size
    rb = random.Random(11)
    o = meta.get("opt", {})
    pp = o.get("paper", (206, 178, 138))
    tint = o.get("tint", (236, 214, 180))
    ink = o.get("ink", (58, 44, 30))
    decor = o.get("decor", (120, 96, 70))
    white = o.get("white", (250, 247, 238))
    card = paper(size, pp, 16, 0.55, tint)
    d = ImageDraw.Draw(card)
    pr = g["photo"]
    card.paste(Image.new("RGB", (pr[2] - pr[0] + 28, pr[3] - pr[1] + 28), white),
               (pr[0] - 14, pr[1] - 14))
    ph = cover_crop(photo, pr[2] - pr[0], pr[3] - pr[1])
    card.paste(ph, pr[:2])
    tape(card, (pr[0] + 30, pr[1] - 10), (150, 46), -4, rb, (255, 246, 214, 185))
    f = font("hand", 38)
    label = meta["place"]
    d.rectangle((g["m"], g["cap_y"] - 20, g["m"] + d.textlength(label, font=f) + 40, g["cap_y"] + 52), fill=white)
    d.text((g["m"] + 20, g["cap_y"] - 6), label, font=f, fill=ink)
    front = vignette(card, 0.12)

    back = paper(size, pp, 16, 0.55, tint)
    d = ImageDraw.Draw(back)
    # ticket stub
    tx, ty = g["stamp"][0] - 60, 100
    tw, th = g["stamp"][2] + 20, 210
    d.rectangle((tx, ty, tx + tw, ty + th), fill=white, outline=decor, width=2)
    for i in range(9):
        d.line((tx + 20 + i * 6, ty + th - 60, tx + 20 + i * 6, ty + th - 20), fill=decor, width=2 if i % 2 else 3)
    d.text((tx + 104, ty + 24), meta["place"].split("·")[-1], font=font("hand", 28), fill=ink)
    d.text((tx + 104, ty + 66), meta["date"], font=font("hand", 22), fill=decor)
    d.text((tx + 104, ty + 100), "ADMIT ONE", font=font("sans", 17), fill=tuple(min(255, int(c * 1.2)) for c in decor))
    pm = postmark_circle(meta["place"], meta["date"], 170, decor, "hand")
    back.paste(pm, (g["pm"][0] + 10, 360), pm)
    d.text((g["body"][0], 96), meta["place"], font=font("hand", 40), fill=ink)
    back, y = write_block(back, meta["text"], (g["body"][0], g["body"][1] + 60),
                          g["body"][2] - g["body"][0], font("hand", 54), 92, ink, rb,
                          bottom=g["body"][3])
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    sx = g["body"][0] + 30
    for ch in meta["sign_text"]:
        jitter_char(layer, ch, (sx, min(y + 36, g["body"][3] + 36)), font("hand", 48), ink + (230,), rb, 2.0)
        sx += font("hand", 48).getlength(ch) + 2
    back = Image.alpha_composite(back.convert("RGBA"), layer).convert("RGB")
    d = ImageDraw.Draw(back)
    d.line((g["body"][0], g["rule_y"], W - g["body"][0], g["rule_y"]), fill=decor, width=3)
    for yy in g["addr"][1]:
        for x in range(g["addr"][0][0], g["addr"][0][1], 20):
            d.line((x, yy, x + 10, yy), fill=decor, width=2)
    return front, vignette(noise(back, 14, 0.4), 0.14)


@theme(id="minimal", name="极简画廊", desc="留白、细线、无装饰、小邮票")
def minimal(photo, meta, size):
    g = geo(size)
    W, H = size
    o = meta.get("opt", {})
    bg = o.get("bg", (245, 243, 237))
    ink = o.get("ink", (70, 68, 62))
    accent = o.get("accent", (140, 136, 126))
    rule = o.get("rule", (204, 200, 190))
    card = Image.new("RGB", (W, H), bg)
    pr = (g["m"] + 40, 90, W - g["m"] - 40, H - 300)
    card.paste(cover_crop(photo, pr[2] - pr[0], pr[3] - pr[1]), pr[:2])
    d = ImageDraw.Draw(card)
    d.line((pr[0], pr[3] + 46, pr[2], pr[3] + 46), fill=rule, width=2)
    f = font("sans", 30)
    tracked(d, meta["place"], (pr[0], pr[3] + 76), f, ink, 6)
    fd = font("sans", 24)
    d.text((pr[2] - d.textlength(meta["date"], font=fd), pr[3] + 82), meta["date"], font=fd, fill=accent)
    front = card

    back = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(back)
    back.paste(stamp_photo(photo, (190, 230), label=None), (W - 270, 100))
    pm = postmark_circle(meta["place"], meta["date"], 150, accent, "sans")
    back.paste(pm, (W - 400, 240), pm)
    tracked(d, meta["place"], (g["body"][0], 96), font("sans", 32), ink, 4)
    d.text((g["body"][0], 148), meta["date"].replace(".", " / "), font=font("sans", 22), fill=accent)
    back, y = write_block(back, meta["text"], (g["body"][0], g["body"][1] + 40),
                          g["body"][2] - g["body"][0], font("hand", 52), 92, ink, random.Random(5),
                          hand=True, bottom=g["body"][3])
    d = ImageDraw.Draw(back)
    d.text((g["body"][0], min(y + 30, g["body"][3] + 30)), meta["sign_text"], font=font("sans", 34),
           fill=tuple(min(255, int(c * 1.5)) for c in ink))
    y2 = (g["rule_y"] - 6) if g.get("rule_y") else (H - 120)
    d.line((g["body"][0], y2, W - g["body"][0], y2), fill=rule, width=1)
    for yy in g["addr"][1]:
        d.line((g["addr"][0][0], yy, g["addr"][0][1], yy), fill=rule, width=1)
    return front, back


# --------------------------------------------------------------------- styles

# 族 + 变体：版式只写一次，颜色/纸张/邮票在变体里换，避免 20 份重复代码
STYLES = {
    "cream": dict(family="cream", name="经典奶油纸", tags=["warm", "classic"], opt={}),
    "cream-ivory": dict(family="cream", name="冷调象牙纸", tags=["cool", "clean"],
                        opt=dict(paper=(249, 248, 244), ink=(38, 44, 54), accent=(104, 114, 134))),
    "cream-sepia": dict(family="cream", name="旧相册", tags=["warm", "retro", "desert"],
                        opt=dict(paper=(243, 233, 214), ink=(64, 46, 32), accent=(138, 110, 78))),
    "cream-blush": dict(family="cream", name="淡粉信纸", tags=["garden", "sakura", "soft"],
                        opt=dict(paper=(247, 239, 237), ink=(56, 44, 46), accent=(142, 104, 106))),
    "ba": dict(family="ba", name="蔚蓝档案蓝", tags=["cool", "city", "sea"], opt={}),
    "ba-navy": dict(family="ba", name="深海蓝", tags=["night", "cool", "city"],
                    opt=dict(blue=(32, 62, 108), deep=(16, 34, 66), sky=(96, 140, 190), ink=(24, 32, 46),
                             back=(246, 248, 252))),
    "ba-mint": dict(family="ba", name="薄荷青", tags=["fresh", "sea", "snow"],
                    opt=dict(blue=(60, 168, 158), deep=(24, 110, 106), sky=(158, 222, 212), ink=(26, 52, 50),
                             back=(248, 252, 251))),
    "airmail": dict(family="airmail", name="复古航空信", tags=["retro", "travel"], opt={}),
    "airmail-olive": dict(family="airmail", name="军绿航空信", tags=["forest", "mountain", "retro"],
                          opt=dict(c1=(104, 116, 70), c2=(44, 74, 60), ink=(46, 58, 42))),
    "airmail-crimson": dict(family="airmail", name="暗红航空信", tags=["desert", "warm", "retro"],
                            opt=dict(c1=(156, 60, 56), c2=(96, 34, 40), ink=(88, 34, 34))),
    "polaroid": dict(family="polaroid", name="拍立得", tags=["warm", "daily"], opt={}),
    "polaroid-cool": dict(family="polaroid", name="冷调拍立得", tags=["cool", "sea", "snow"],
                          opt=dict(bg=(230, 235, 238), ink=(40, 48, 56))),
    "polaroid-dusk": dict(family="polaroid", name="暮色拍立得", tags=["sunset", "night", "garden"],
                          opt=dict(bg=(234, 226, 228), ink=(62, 46, 52))),
    "kraft": dict(family="kraft", name="手账牛皮纸", tags=["warm", "market", "retro"], opt={}),
    "kraft-coffee": dict(family="kraft", name="深棕票根", tags=["ancient", "desert"],
                         opt=dict(paper=(172, 144, 116), tint=(206, 182, 154), ink=(58, 42, 30),
                                  decor=(104, 78, 56), white=(246, 242, 232))),
    "kraft-sage": dict(family="kraft", name="灰绿手账", tags=["forest", "mountain", "garden"],
                       opt=dict(paper=(186, 190, 166), tint=(222, 224, 204), ink=(64, 70, 52),
                                decor=(104, 112, 86), white=(250, 250, 242))),
    "minimal": dict(family="minimal", name="极简画廊", tags=["clean", "sea"], opt={}),
    "minimal-slate": dict(family="minimal", name="冷灰画廊", tags=["cool", "city", "snow"],
                          opt=dict(bg=(238, 240, 242), ink=(58, 64, 72), accent=(126, 132, 142),
                                   rule=(198, 204, 210))),
    "minimal-sand": dict(family="minimal", name="沙色画廊", tags=["warm", "desert"],
                         opt=dict(bg=(246, 242, 232), ink=(74, 66, 54), accent=(148, 132, 108),
                                  rule=(212, 204, 188))),
    "minimal-charcoal": dict(family="minimal", name="炭黑画廊", tags=["night", "modern", "mono"],
                             opt=dict(bg=(233, 233, 231), ink=(34, 34, 36), accent=(118, 118, 120),
                                      rule=(194, 194, 192))),
}

MOOD_RULES = [
    (["雪", "冰川", "极地", "北欧", "冰岛", "南极", "芬兰", "挪威", "瑞士", "少女峰", "蓝湖", "冰"],
     ["ba-mint", "minimal-slate", "cream-ivory", "polaroid-cool"]),
    (["海", "岛", "沙滩", "湾", "港", "礁", "希腊", "圣托里尼", "巴厘", "马尔代夫",
      "波利尼西亚", "大堡礁", "悉尼", "下龙湾", "威尼斯"], ["minimal", "polaroid-cool", "ba", "ba-mint"]),
    (["沙漠", "市集", "香料", "日落", "摩洛哥", "马拉喀什", "埃及", "迪拜", "约旦", "佩特拉",
      "以色列", "卡帕多奇亚", "沙"], ["cream-sepia", "kraft", "airmail-crimson", "minimal-sand"]),
    (["古", "寺", "宫", "堡", "庙", "遗址", "塔", "长城", "故宫", "吴哥", "罗马", "雅典",
      "京都", "奈良", "稻荷", "神社", "布达拉"], ["kraft-coffee", "airmail-olive", "minimal-sand", "cream-sepia"]),
    (["夜", "霓虹", "东京", "纽约", "香港", "上海", "首尔", "涩谷", "时代广场", "新加坡", "街"],
     ["ba-navy", "polaroid-dusk", "minimal-slate", "ba"]),
    (["樱", "花", "园", "公园", "庭", "望江楼", "西湖", "苏州"], ["polaroid-dusk", "cream", "kraft-sage", "minimal-sand"]),
    (["山", "林", "峡", "原", "湖", "草原", "张家界", "九寨", "桂林", "黄山", "班夫", "皇后镇",
      "米尔福德", "高地", "新天鹅堡"], ["kraft-sage", "airmail-olive", "minimal", "cream-ivory"]),
    (["城", "建筑", "广场", "十字路口", "巴黎", "伦敦", "巴塞罗那", "布拉格", "阿姆斯特丹", "维也纳"],
     ["ba", "minimal", "polaroid", "cream"]),
]


def _stable_hash(text):
    return sum(ord(c) for c in text) % 997


def pick_style(place, hint="", date=""):
    """规则兜底：按地点/场景关键词挑一组候选，再用日期地点做稳定散列，AI 不可用时也不会天天同一款。"""
    text = f"{place} {hint}"
    for keys, styles in MOOD_RULES:
        if any(k in text for k in keys):
            return styles[_stable_hash(date + place) % len(styles)]
    base = ["cream", "minimal", "ba", "polaroid"]
    return base[_stable_hash(date + place) % len(base)]


# --------------------------------------------------------------------- runner

def render(photo_path, place, date, text, sign, style_id, outdir):
    photo = Image.open(photo_path).convert("RGB")
    size = card_size(photo)
    st = STYLES[style_id]
    # 卡面标题只放地名，压掉换行并限长，避免长文本把版式顶破
    place = " ".join(str(place or "").split())[:16] or "旅行"
    text = str(text or "")[:180]
    meta = dict(place=place, date=date, text=text, sign=sign, sign_text=(f"—{sign}" if sign else ""), opt=st["opt"])
    front, back = THEMES[st["family"]]["fn"](photo, meta, size)
    out = Path(outdir) / style_id
    out.mkdir(parents=True, exist_ok=True)
    front.save(out / "card-front.png")
    back.save(out / "card-back.png")
    W, H = size
    flat = Image.new("RGB", (W * 2 + 40, H), (255, 255, 255))
    flat.paste(front, (0, 0))
    flat.paste(back, (W + 40, 0))
    flat.save(out / "card-both.png")
    return out


def contact_sheet(items, outdir, cols=3, cell_h=560):
    """items: list of (theme_id, front_path, back_path)"""
    thumbs = []
    for tid, fp, bp in items:
        row = Image.new("RGB", (0, 0))
        imgs = [Image.open(fp), Image.open(bp)]
        h = cell_h
        scaled = [im.resize((int(im.width * h / im.height), h), Image.LANCZOS) for im in imgs]
        w = sum(i.width for i in scaled) + 12
        row = Image.new("RGB", (w, h), (255, 255, 255))
        row.paste(scaled[0], (0, 0))
        row.paste(scaled[1], (scaled[0].width + 12, 0))
        thumbs.append((tid, row))
    cell_w = max(t[1].width for t in thumbs)
    rows = (len(thumbs) + cols - 1) // cols
    sheet = Image.new("RGB", (cell_w * cols + 40 * (cols + 1), (cell_h + 90) * rows + 40), (255, 255, 255))
    d = ImageDraw.Draw(sheet)
    for i, (tid, im) in enumerate(thumbs):
        c, r = i % cols, i // cols
        x = 40 + c * (cell_w + 40) + (cell_w - im.width) // 2
        y = 40 + r * (cell_h + 90)
        sheet.paste(im, (x, y))
        d.text((x, y + cell_h + 14), f"{tid} · {STYLES[tid]['name']}", font=font("sans", 26), fill=(60, 60, 60))
        d.text((x, y + cell_h + 48), THEMES[STYLES[tid]["family"]]["desc"], font=font("sans", 20), fill=(130, 130, 130))
    sheet.save(Path(outdir) / "styles-contact-sheet.png")
    return Path(outdir) / "styles-contact-sheet.png"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--photo")
    ap.add_argument("--place")
    ap.add_argument("--date")
    ap.add_argument("--text")
    ap.add_argument("--sign", default="")
    ap.add_argument("--style", default="cream")
    ap.add_argument("--auto", action="store_true", help="按地点关键词自动选款")
    ap.add_argument("--all", action="store_true", help="render every style and a contact sheet")
    ap.add_argument("--outdir", default=".")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()

    if a.list:
        fam = {}
        for k, v in STYLES.items():
            fam.setdefault(v["family"], []).append((k, v))
        for f, items in fam.items():
            print(f"[{f}] {THEMES[f]['name']}")
            for k, v in items:
                print(f"    {k:17s} {v['name']}   tags: {','.join(v['tags'])}")
        return
    if not (a.photo and a.place and a.date and a.text):
        ap.error("--photo --place --date --text are required")

    if a.all:
        items = []
        for sid in STYLES:
            out = render(a.photo, a.place, a.date, a.text, a.sign, sid, a.outdir)
            items.append((sid, out / "card-front.png", out / "card-back.png"))
        print(json.dumps({"sheet": str(contact_sheet(items, a.outdir, cols=6, cell_h=420))},
                         ensure_ascii=False))
    else:
        sid = pick_style(a.place, "", a.date) if a.auto else a.style
        out = render(a.photo, a.place, a.date, a.text, a.sign, sid, a.outdir)
        print(json.dumps({"style": sid, "name": STYLES[sid]["name"], "dir": str(out),
                          "auto": bool(a.auto)}, ensure_ascii=False))


if __name__ == "__main__":
    main()


