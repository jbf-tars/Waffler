#!/usr/bin/env python3
"""Waffler's pictures for the Windows installer's wizard
(installer/windows/wizard): the app icon in the corner of each page, and the
app's dark brown background with the waffle on it beside the last page, at every size
Inno Setup picks from for the screen's DPI (WizardSmallImageFile and
WizardImageFile in installer/windows/Waffler.iss).

    python scripts/installer_images.py        # from the repository root

Made from icon_master_1024.png, so a new logo is one run away.
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "installer" / "windows" / "wizard"
BG = (0x12, 0x10, 0x0E)                 # the app's dark brown (ui/meetings.css, dark --bg)
# Inno Setup's sizes for 100, 125, 150, 175, 200, 225 and 250% DPI.
LARGE = [(164, 314), (192, 386), (246, 459), (273, 556), (328, 604), (355, 700), (410, 797)]
SMALL = [(55, 55), (64, 68), (83, 80), (92, 97), (110, 106), (119, 123), (138, 140)]


def _icon(side: int) -> Image.Image:
    return Image.open(ROOT / "icon_master_1024.png").convert("RGBA").resize((side, side), Image.LANCZOS)


def small(w: int, h: int) -> Image.Image:
    """The icon, as large as fits, centred on a transparent picture."""
    side = min(w, h)
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    im.alpha_composite(_icon(side), ((w - side) // 2, (h - side) // 2))
    return im


def large(w: int, h: int) -> Image.Image:
    """The dark panel: the mark at half the width, a third of the way down."""
    im = Image.new("RGBA", (w, h), BG + (255,))
    side = round(w * 0.5)
    im.alpha_composite(_icon(side), ((w - side) // 2, round(h * 0.36) - side // 2))
    return im.convert("RGB")


def main(out: Path = OUT) -> Path:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    for w, h in SMALL:
        small(w, h).save(out / f"small-{w}x{h}.png", optimize=True)
    for w, h in LARGE:
        large(w, h).save(out / f"large-{w}x{h}.png", optimize=True)
    return out


if __name__ == "__main__":
    print(f"wrote {main()}")
