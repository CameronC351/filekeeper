"""Draws the FileKeeper icon (an envelope with a safety check) and writes .png, .ico and (on a Mac) .icns.

Needs Pillow:  pip install pillow      Run:  python packaging/make_icons.py
The generated files are committed, so building the app does not need this.
"""

import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).parent / "icons"
BLUE, DARK, WHITE, GREEN = (36, 87, 214), (24, 62, 160), (255, 255, 255), (30, 160, 90)


def draw(size: int = 1024) -> Image.Image:
    s = size
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([s * .04, s * .04, s * .96, s * .96], radius=s * .22, fill=BLUE)
    # envelope
    x0, y0, x1, y1 = s * .17, s * .27, s * .83, s * .70
    d.rounded_rectangle([x0, y0, x1, y1], radius=s * .05, fill=WHITE)
    d.line([(x0 + s * .02, y0 + s * .02), (s * .5, s * .52), (x1 - s * .02, y0 + s * .02)], fill=BLUE, width=int(s * .035), joint="curve")
    # safety badge
    cx, cy, r = s * .70, s * .70, s * .19
    d.ellipse([cx - r - s * .025, cy - r - s * .025, cx + r + s * .025, cy + r + s * .025], fill=DARK)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=GREEN)
    d.line([(cx - r * .48, cy + r * .02), (cx - r * .10, cy + r * .40), (cx + r * .52, cy - r * .36)], fill=WHITE,
           width=int(s * .05), joint="curve")
    return img


def main() -> None:
    OUT.mkdir(exist_ok=True)
    big = draw(1024)
    big.save(OUT / "filekeeper.png")
    big.resize((256, 256), Image.LANCZOS).save(OUT / "filekeeper-256.png")
    sizes = [16, 24, 32, 48, 64, 128, 256]
    big.save(OUT / "filekeeper.ico", sizes=[(n, n) for n in sizes])
    if sys.platform == "darwin":
        iconset = OUT / "filekeeper.iconset"
        iconset.mkdir(exist_ok=True)
        for n in (16, 32, 128, 256, 512):
            big.resize((n, n), Image.LANCZOS).save(iconset / f"icon_{n}x{n}.png")
            big.resize((n * 2, n * 2), Image.LANCZOS).save(iconset / f"icon_{n}x{n}@2x.png")
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(OUT / "filekeeper.icns")], check=True)
        for p in iconset.iterdir():
            p.unlink()
        iconset.rmdir()


if __name__ == "__main__":
    main()
