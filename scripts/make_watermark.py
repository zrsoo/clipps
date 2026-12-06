"""Build assets/brand/watermark.png (the circular avatar, full opacity) from assets/brand/profile.jpg.

The profile picture is a 750x1000 image whose avatar is the white 750x750 square between grey bars; the
socials crop that square to a circle, so the watermark does the same. Opacity is applied at render time
(render.watermark_opacity). Run: python scripts/make_watermark.py
"""
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
SRC, DST, SIZE, SS = ROOT / "assets/brand/profile.jpg", ROOT / "assets/brand/watermark.png", 512, 4


def main() -> None:
    im = Image.open(SRC).convert("RGB")
    rows = [y for y in range(im.height) if min(im.getpixel((5, y))) >= 250]  # the white avatar square
    top, bottom = rows[0], rows[-1] + 1
    side = min(bottom - top, im.width)
    left = (im.width - side) // 2
    sq = im.crop((left, top, left + side, top + side)).resize((SIZE, SIZE), Image.LANCZOS).convert("RGBA")
    mask = Image.new("L", (SIZE * SS, SIZE * SS), 0)  # supersampled for a smooth edge
    ImageDraw.Draw(mask).ellipse((0, 0, SIZE * SS - 1, SIZE * SS - 1), fill=255)
    mask = mask.resize((SIZE, SIZE), Image.LANCZOS)
    sq.putalpha(ImageChops.multiply(sq.getchannel("A"), mask))
    sq.save(DST)
    print(f"{DST.relative_to(ROOT)}: {SIZE}x{SIZE} from the {side}px square at y={top}")


if __name__ == "__main__":
    main()
