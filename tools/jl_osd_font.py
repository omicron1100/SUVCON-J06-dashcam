#!/usr/bin/env python3
"""
JieLi AC57xx (DV17) 2bpp Video OSD Font Builder & Previewer.

Exact hardware 2bpp glyph layout at 0x040bcf80 (17,024 bytes = 0x4280):
  * 0x040bcf80..0x040bee80 : 31 GB2312 Chinese province glyphs (256B each = 32x32 @ 2bpp)
  * 0x040bee80..0x040c1200 : 71 ASCII glyphs (128B each = 16x32 @ 2bpp)
      Charset (at 0x040bcf26):
        0123456789/:- ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz!"#$%

  Each 128B ASCII glyph is 16 row-pairs (y=2r, y=2r+1), 8 bytes per row-pair:
    byte bx (0..7):
      lo nibble -> x = 2*bx     : bits[1:0] = (x, 2r), bits[3:2] = (x, 2r+1)
      hi nibble -> x = 2*bx + 1 : bits[1:0] = (x, 2r), bits[3:2] = (x, 2r+1)
  2-bit palette: 0=transparent, 1=black outline, 2=foreground color, 3=foreground color2.

Usage:
  python3 tools/jl_osd_font.py --ttf "~/Downloads/fonts/kenney_kenney-fonts/Fonts/Kenney Mini Square Mono.ttf" \\
      --out work/osd_kenney_mini_mono.bin --preview work/boot_assets/preview.png
"""
import argparse
import os
import subprocess
import sys

ASCII_CHARSET = '0123456789/:- ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz!"#$%'
assert len(ASCII_CHARSET) == 71
ASCII_FONT_ADDR = 0x040BEE80
ASCII_FONT_SIZE = len(ASCII_CHARSET) * 128  # 9088 bytes


def encode_glyph_16x32(grid) -> bytes:
    """Pack a 32x16 grid of 2-bit values (0..3) into 128 bytes (JieLi vertical-pair 2bpp)."""
    out = bytearray(128)
    for r in range(16):
        for bx in range(8):
            x0, x1 = bx * 2, bx * 2 + 1
            lo = (grid[r * 2][x0] & 3) | ((grid[r * 2 + 1][x0] & 3) << 2)
            hi = (grid[r * 2][x1] & 3) | ((grid[r * 2 + 1][x1] & 3) << 2)
            out[r * 8 + bx] = lo | (hi << 4)
    return bytes(out)


def decode_glyph_16x32(raw: bytes):
    """Unpack 128 bytes into a 32x16 grid of 2-bit values (0..3)."""
    grid = [[0] * 16 for _ in range(32)]
    for r in range(16):
        for bx in range(8):
            b = raw[r * 8 + bx]
            lo, hi = b & 0xF, b >> 4
            grid[r * 2][bx * 2] = lo & 3
            grid[r * 2 + 1][bx * 2] = (lo >> 2) & 3
            grid[r * 2][bx * 2 + 1] = hi & 3
            grid[r * 2 + 1][bx * 2 + 1] = (hi >> 2) & 3
    return grid


def add_outline(fg_grid, outline_px: int = 1):
    """Turn a boolean 32x16 foreground mask into a 2bpp grid (2=fg, 1=1px outline, 0=bg)."""
    out = [[2 if fg_grid[y][x] else 0 for x in range(16)] for y in range(32)]
    if outline_px <= 0:
        return out
    for y in range(32):
        for x in range(16):
            if out[y][x] != 0:
                continue
            hit = False
            for dy in range(-outline_px, outline_px + 1):
                ny = y + dy
                if 0 <= ny < 32:
                    for dx in range(-outline_px, outline_px + 1):
                        nx = x + dx
                        if 0 <= nx < 16 and fg_grid[ny][nx]:
                            hit = True
                            break
                if hit:
                    break
            if hit:
                out[y][x] = 1
    return out


def rasterize_ttf_to_ascii_table(ttf_path: str, pointsize: int = 20, y_offset: int = 0,
                                 outline: int = 1, threshold: int = 110, bold: bool = False) -> bytes:
    """Rasterize all 71 ASCII glyphs from a TTF via ImageMagick into a 9088-byte JieLi 2bpp table."""
    ttf_path = os.path.expanduser(ttf_path)
    if not os.path.exists(ttf_path):
        raise FileNotFoundError(ttf_path)
    out = bytearray()
    for ch in ASCII_CHARSET:
        if ch == " ":
            out += b"\x00" * 128
            continue
        # Escape special ImageMagick label prefixes
        lbl = "\\" + ch if ch in ("@", "%", "\\") else ch
        cmd = [
            "magick", "-size", "16x32", "xc:black",
            "-fill", "white",
            "-font", ttf_path,
            "-pointsize", str(pointsize),
            "-gravity", "Center",
            "+antialias",
        ]
        if bold:
            cmd += ["-stroke", "white", "-strokewidth", "1"]
        cmd += [
            "-annotate", f"+0+{y_offset}" if y_offset >= 0 else f"+0{y_offset}", lbl,
            "-depth", "8", "gray:-",
        ]
        raw = subprocess.check_output(cmd)
        assert len(raw) == 16 * 32, f"unexpected raster size {len(raw)}"
        # Leave 1px margin at x=0/15, y=0/31 so outline never clips off the cell edge
        fg = [[raw[y * 16 + x] >= threshold for x in range(16)] for y in range(32)]
        grid = add_outline(fg, outline_px=outline)
        out += encode_glyph_16x32(grid)
    assert len(out) == ASCII_FONT_SIZE
    return bytes(out)


def render_sample_strip_rgb(ascii_table: bytes, text: str, fg_rgb=(255, 255, 255),
                            bg_rgb=(36, 42, 52), scale: int = 2) -> tuple[int, int, bytes]:
    """Render a text string using a 9088-byte JieLi 2bpp ASCII font table into RGB24 bytes."""
    w = len(text) * 16
    h = 32
    buf = bytearray(w * h * 3)
    for y in range(h):
        for x in range(w):
            i = (y * w + x) * 3
            buf[i:i + 3] = bytes(bg_rgb)
    for ci, ch in enumerate(text):
        idx = ASCII_CHARSET.find(ch)
        if idx < 0:
            continue
        grid = decode_glyph_16x32(ascii_table[idx * 128 : (idx + 1) * 128])
        for y in range(32):
            for x in range(16):
                v = grid[y][x]
                if v == 0:
                    continue
                rgb = (0, 0, 0) if v == 1 else fg_rgb
                i = (y * w + ci * 16 + x) * 3
                buf[i:i + 3] = bytes(rgb)
    if scale == 1:
        return w, h, bytes(buf)
    sw, sh = w * scale, h * scale
    sbuf = bytearray(sw * sh * 3)
    for y in range(h):
        for x in range(w):
            px = buf[(y * w + x) * 3 : (y * w + x) * 3 + 3]
            for dy in range(scale):
                for dx in range(scale):
                    j = ((y * scale + dy) * sw + (x * scale + dx)) * 3
                    sbuf[j:j + 3] = px
    return sw, sh, bytes(sbuf)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ttf", required=True, help="Path to .ttf font file")
    ap.add_argument("--pointsize", type=int, default=18, help="Pointsize for 16x32 cell")
    ap.add_argument("--y-offset", type=int, default=0, help="Vertical pixel offset")
    ap.add_argument("--outline", type=int, default=1, help="Outline width in px (0 or 1)")
    ap.add_argument("--bold", action="store_true", help="Add 1px stroke thickening")
    ap.add_argument("--out", required=True, help="Output 9088-byte binary ASCII font table")
    ap.add_argument("--preview", default=None, help="Optional PNG preview path")
    ap.add_argument("--sample", default="SUVCON  2026-12-12 23:15:00", help="Sample text for preview")
    a = ap.parse_args()

    tbl = rasterize_ttf_to_ascii_table(a.ttf, a.pointsize, a.y_offset, a.outline, bold=a.bold)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    open(a.out, "wb").write(tbl)
    print(f"Wrote {len(tbl)}B JieLi 2bpp ASCII font -> {a.out}")

    if a.preview:
        w, h, rgb = render_sample_strip_rgb(tbl, a.sample, scale=2)
        p = subprocess.run(
            ["magick", "-size", f"{w}x{h}", "-depth", "8", "rgb:-", a.preview],
            input=rgb, check=True,
        )
        print(f"Wrote preview ({w}x{h}) -> {a.preview}")


if __name__ == "__main__":
    main()
