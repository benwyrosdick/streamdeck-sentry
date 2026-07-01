"""Generate the 1000x360 landscape store card for the Sentry Insights plugin.

Matches the official StreamController store style (dark gradient, large plugin
name + smaller subtitle) with a subtle Sentry-purple accent glow and the plugin
glyph on the left. Supersamples then downsamples with LANCZOS for crisp text.

Run: python scripts/gen_thumbnail.py
"""
import os

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "store", "Thumbnail.png")
GLYPH = os.path.join(ROOT, "assets", "issue.png")

W, H = 1000, 360
S = 3  # supersample factor
TITLE = "Sentry Insights"
SUBTITLE = "Sentry issue insights on your Stream Deck"

BG_TOP = (26, 22, 36)     # near-black, faint violet tint
BG_BOTTOM = (12, 10, 16)
ACCENT = (88, 74, 120)    # Sentry-ish purple glow
WHITE = (255, 255, 255)
SUBTLE = (178, 170, 194)

TITLE_FONTS = [
    "/usr/share/fonts/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/TTF/LiberationSans-Bold.ttf",
    "/usr/share/fonts/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
BODY_FONTS = [
    "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/TTF/LiberationSans-Regular.ttf",
    "/usr/share/fonts/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def load_font(candidates, size):
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def gradient(pw, ph):
    strip = Image.new("RGB", (1, ph))
    for y in range(ph):
        t = y / (ph - 1)
        strip.putpixel((0, y), tuple(
            int(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t) for i in range(3)
        ))
    return strip.resize((pw, ph)).convert("RGBA")


def main():
    pw, ph = W * S, H * S
    img = gradient(pw, ph)

    # Soft purple accent glow behind the glyph (left side).
    glow = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    cx, cy, r = int(pw * 0.16), ph // 2, int(ph * 0.62)
    gd.ellipse([cx - r, cy - r, cx + r, cy + r], fill=ACCENT + (90,))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=ph * 0.12))
    img.alpha_composite(glow)

    pad = int(64 * S)

    # Glyph on the left, vertically centered.
    gsize = int(196 * S)
    if os.path.exists(GLYPH):
        glyph = Image.open(GLYPH).convert("RGBA").resize((gsize, gsize), Image.LANCZOS)
        img.alpha_composite(glyph, (pad, (ph - gsize) // 2))
        text_x = pad + gsize + int(56 * S)
    else:
        text_x = pad

    # Title + subtitle, left-aligned after the glyph, shrunk to fit the width
    # remaining before the right padding, block vertically centered.
    d = ImageDraw.Draw(img)
    avail = pw - text_x - pad

    def fit_font(text, candidates, start_size):
        size = start_size
        while size > 8:
            font = load_font(candidates, size)
            box = d.textbbox((0, 0), text, font=font)
            if box[2] - box[0] <= avail:
                return font
            size -= 2 * S
        return load_font(candidates, size)

    title_font = fit_font(TITLE, TITLE_FONTS, int(92 * S))
    sub_font = fit_font(SUBTITLE, BODY_FONTS, int(38 * S))

    tb = d.textbbox((0, 0), TITLE, font=title_font)
    sb = d.textbbox((0, 0), SUBTITLE, font=sub_font)
    title_h = tb[3] - tb[1]
    sub_h = sb[3] - sb[1]
    gap = int(26 * S)
    block_h = title_h + gap + sub_h
    top = (ph - block_h) // 2

    d.text((text_x - tb[0], top - tb[1]), TITLE, font=title_font, fill=WHITE)
    d.text((text_x - sb[0], top + title_h + gap - sb[1]), SUBTITLE,
           font=sub_font, fill=SUBTLE)

    out = img.convert("RGB").resize((W, H), Image.LANCZOS)
    out.save(OUT)
    print(f"wrote {OUT} ({W}x{H})")


if __name__ == "__main__":
    main()
