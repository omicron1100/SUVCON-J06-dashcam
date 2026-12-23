#!/usr/bin/env python3
"""Rasterize text with a (pixel) TTF via ImageMagick into a 1bpp bitmap.

For pixel fonts pick a point size where the outlines land exactly on the pixel grid
(Kenney Pixel: multiples of 16; Kenney Mini / Mini Square / Pixel Square: multiples of 8),
then rendering is lossless and thresholding at 50% is exact.
"""
import functools
import os
import subprocess

CANVAS_W = 1400
CANVAS_H = 96
BASELINE = 64


@functools.lru_cache(maxsize=None)
def _raster(ttf: str, size: int, text: str):
    lbl = text.replace("\\", "\\\\").replace("%", "%%")
    if lbl.startswith("@"):
        lbl = "\\" + lbl
    raw = subprocess.check_output([
        "magick", "-size", f"{CANVAS_W}x{CANVAS_H}", "xc:black", "-font", ttf, "-pointsize", str(size),
        "-fill", "white", "-annotate", f"+8+{BASELINE}", lbl, "-depth", "8", "gray:-",
    ])
    return [[1 if raw[y * CANVAS_W + x] >= 128 else 0 for x in range(CANVAS_W)] for y in range(CANVAS_H)]


@functools.lru_cache(maxsize=None)
def vmetrics(ttf: str, size: int):
    """(top, bottom) ink rows of 'Hgjy' relative to the canvas, used to centre every string alike."""
    px = _raster(ttf, size, "Hgjy")
    rows = [y for y in range(CANVAS_H) if any(px[y])]
    return rows[0], rows[-1]


def has_glyphs(ttf: str, size: int, text: str) -> bool:
    """True if every non-space character of text draws some ink."""
    for ch in set(text) - {" "}:
        if not any(any(r) for r in _raster(ttf, size, ch)):
            return False
    return True


def render(text: str, ttf: str, size: int, h: int):
    """Return (w, px) with px h rows; text vertically centred on the font's H..g extent."""
    ttf = os.path.expanduser(ttf)
    px = _raster(ttf, size, text)
    cols = [x for x in range(CANVAS_W) if any(px[y][x] for y in range(CANVAS_H))]
    if not cols:
        return 1, [[0] for _ in range(h)]
    x0, x1 = cols[0], cols[-1]
    if x1 >= CANVAS_W - 2:
        raise ValueError(f"text too wide for canvas: {text!r}")
    top, bot = vmetrics(ttf, size)
    y0 = top - (h - (bot - top + 1)) // 2
    out = []
    for y in range(y0, y0 + h):
        out.append(px[y][x0:x1 + 1] if 0 <= y < CANVAS_H else [0] * (x1 - x0 + 1))
    return x1 - x0 + 1, out
