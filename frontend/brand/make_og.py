#!/usr/bin/python3
"""Build frontend/brand/og.png (1200x630) for link previews.

Layout:
  - left 55%: photos/hkg.jpg cover-cropped, soft gradient into the night colour
  - right 45%: logo, title, subline, city labels on --night (#0d0e11)
  - photo credit small, bottom-left over the photo

Fonts: frontend/brand/fonts/SchibstedGrotesk-var.ttf (OFL, variable 400-900)
if present, else DejaVu Sans. Run: /usr/bin/python3 frontend/brand/make_og.py
"""
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

BRAND = Path(__file__).resolve().parent
FRONTEND = BRAND.parent
OUT = BRAND / "og.png"

W, H = 1200, 630
PHOTO_W = int(W * 0.55)          # 660 px
NIGHT = (13, 14, 17)             # --night #0d0e11
INK = (242, 240, 235)            # --ink
MUTED = (169, 166, 159)          # muted #a9a69f
GREEN = (65, 196, 147)           # --go #41c493

FONT_DIR = BRAND / "fonts"
VAR_FONT = FONT_DIR / "SchibstedGrotesk-var.ttf"
DEJAVU_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
DEJAVU_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def load_font(size: int, bold: bool) -> ImageFont.FreeTypeFont:
    """Schibsted Grotesk variable font (named instance) if available, else DejaVu."""
    if VAR_FONT.exists():
        f = ImageFont.truetype(str(VAR_FONT), size)
        f.set_variation_by_name("Bold" if bold else "Regular")
        return f
    path = DEJAVU_BOLD if bold else DEJAVU_REG
    print(f"  note: falling back to {path}")
    return ImageFont.truetype(path, size)


def cover_crop(im: Image.Image, w: int, h: int) -> Image.Image:
    """Scale and centre-crop to exactly w x h."""
    scale = max(w / im.width, h / im.height)
    im = im.resize((round(im.width * scale), round(im.height * scale)), Image.LANCZOS)
    left = (im.width - w) // 2
    top = (im.height - h) // 2
    return im.crop((left, top, left + w, top + h))


def render_logo(size: int) -> Image.Image:
    """Render logo.svg to a PNG at `size` px via rsvg-convert."""
    tmp = BRAND / "_og_logo.png"
    subprocess.run(
        ["/usr/bin/rsvg-convert", "-w", str(size), "-h", str(size),
         str(BRAND / "logo.svg"), "-o", str(tmp)],
        check=True,
    )
    im = Image.open(tmp).convert("RGBA")
    tmp.unlink()
    return im


def main() -> None:
    # Canvas + photo on the left 55%.
    canvas = Image.new("RGB", (W, H), NIGHT)
    photo = cover_crop(Image.open(FRONTEND / "photos" / "hkg.jpg").convert("RGB"), PHOTO_W, H)
    canvas.paste(photo, (0, 0))

    # Soft dark gradient from the photo into the right (night) side.
    fade_w = 260
    grad = Image.new("L", (fade_w, 1), 0)
    for x in range(fade_w):
        grad.putpixel((x, 0), round(255 * (x / (fade_w - 1)) ** 1.5))
    grad = grad.resize((fade_w, H)).filter(ImageFilter.GaussianBlur(6))
    night = Image.new("RGB", (fade_w, H), NIGHT)
    canvas.paste(night, (PHOTO_W - fade_w, 0), grad)

    draw = ImageDraw.Draw(canvas)

    # Right panel: logo, title, subline, city labels.
    panel_x = PHOTO_W + 44
    logo = render_logo(120)
    canvas.paste(logo, (panel_x, 96), logo)

    title_y = 258
    draw.text((panel_x, title_y), "Fares from", font=load_font(64, bold=True), fill=INK)
    draw.text((panel_x, title_y + 74), "Singapore", font=load_font(64, bold=True), fill=INK)
    draw.text((panel_x, title_y + 168), "Cheapest full-service", font=load_font(30, bold=False), fill=MUTED)
    draw.text((panel_x, title_y + 206), "flights, checked daily", font=load_font(30, bold=False), fill=MUTED)
    draw.text((panel_x, title_y + 268), "Hong Kong · Shanghai · Tokyo",
              font=load_font(24, bold=True), fill=GREEN)

    # Photo credit, bottom-left, dark backing for contrast.
    credit_font = load_font(16, bold=False)
    credit = "Photo: Benh LIEU SONG, CC BY-SA 4.0"
    bbox = draw.textbbox((0, 0), credit, font=credit_font)
    cw, ch = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad = 10
    cx, cy = 24, H - 24 - ch - 2 * pad
    scrim = Image.new("RGBA", (cw + 2 * pad, ch + 2 * pad), (13, 14, 17, 190))
    canvas.paste(scrim, (cx - pad, cy - pad), scrim)
    draw = ImageDraw.Draw(canvas)
    draw.text((cx, cy), credit, font=credit_font, fill=(216, 213, 207))

    canvas.save(OUT, "PNG")
    print(f"wrote {OUT} ({W}x{H})")


if __name__ == "__main__":
    main()

# WhatsApp skips link previews over ~600 KB; the PNG is ~850 KB, so the pages
# point at a JPEG copy (~160 KB). Added parent-side 2026-12-08.
if __name__ == "__main__":
    from PIL import Image as _Image
    _here = __import__("pathlib").Path(__file__).resolve().parent
    _Image.open(_here / "og.png").convert("RGB").save(
        _here / "og.jpg", quality=86, optimize=True, progressive=True)
