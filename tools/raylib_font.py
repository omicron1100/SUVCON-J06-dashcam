#!/usr/bin/env python3
"""Extract raylib's built-in default font (LoadFontDefault in src/rtext.c) and render text with it.

Glyphs: 224 chars, codepoints 32..255 (Basic Latin + Latin-1), 10 px tall, 1 bpp.
Rendering mimics DrawText(text, x, y, fontSize=10*scale): glyph scaled by `scale`,
advance = width*scale + spacing (spacing = scale, as DrawText uses fontSize/10).
"""
import os
import re

RAYLIB_RTEXT = os.path.expanduser("~/programming/tools/raylib/src/rtext.c")
CHARS_HEIGHT = 10


def load(rtext_path: str = RAYLIB_RTEXT):
    src = open(rtext_path, encoding="utf-8").read()
    body = src[src.index("void LoadFontDefault(void)"):]
    data_txt = body[body.index("defaultFontData[512]"):]
    data_txt = data_txt[data_txt.index("{") + 1: data_txt.index("}")]
    data = [int(v, 16) for v in re.findall(r"0x[0-9a-fA-F]+", data_txt)]
    assert len(data) == 512
    w_txt = body[body.index("charsWidth[224]"):]
    w_txt = w_txt[w_txt.index("{") + 1: w_txt.index("}")]
    widths = [int(v) for v in re.findall(r"\d+", w_txt)]
    assert len(widths) == 224

    # 128x128 atlas, one bit per pixel, 32 px per u32, bit j -> x offset j
    atlas = [[0] * 128 for _ in range(128)]
    for counter, word in enumerate(data):
        base = counter * 32
        for j in range(32):
            if word >> j & 1:
                i = base + j
                atlas[i // 128][i % 128] = 1

    glyphs = {}
    div = 1
    line, cur_x, test_x = 0, div, div
    for i in range(224):
        w = widths[i]
        x, y = cur_x, div + line * (CHARS_HEIGHT + div)
        test_x += w + div
        if test_x >= 128:
            line += 1
            cur_x = 2 * div + w
            test_x = cur_x
            x, y = div, div + line * (CHARS_HEIGHT + div)
        else:
            cur_x = test_x
        glyphs[32 + i] = [row[x:x + w] for row in atlas[y:y + CHARS_HEIGHT]]
    return glyphs


_GLYPHS = None


def glyphs():
    global _GLYPHS
    if _GLYPHS is None:
        _GLYPHS = load()
    return _GLYPHS


def text_width(text: str, scale: int = 2, spacing: int = None) -> int:
    g = glyphs()
    sp = scale if spacing is None else spacing
    w = 0
    for i, ch in enumerate(text):
        gl = g.get(ord(ch), g[ord("?")])
        w += len(gl[0]) * scale
        if i != len(text) - 1:
            w += sp
    return w


def render(text: str, scale: int = 2, spacing: int = None):
    """Return (w, h, px) with px[y][x] in {0,1}; h = 10*scale."""
    g = glyphs()
    sp = scale if spacing is None else spacing
    w = text_width(text, scale, sp)
    h = CHARS_HEIGHT * scale
    px = [[0] * max(w, 1) for _ in range(h)]
    x0 = 0
    for ch in text:
        gl = g.get(ord(ch), g[ord("?")])
        gw = len(gl[0])
        for y in range(CHARS_HEIGHT):
            for x in range(gw):
                if gl[y][x]:
                    for dy in range(scale):
                        for dx in range(scale):
                            px[y * scale + dy][x0 + x * scale + dx] = 1
        x0 += gw * scale + sp
    return w, h, px
