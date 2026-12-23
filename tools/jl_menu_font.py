#!/usr/bin/env python3
"""
Re-render the English menu strings of str.res with raylib's default font (default)
or any TTF (--ttf FONT --size N --small-size M; pixel fonts need grid-exact sizes).

  python3 tools/jl_menu_font.py \
      --in  work/unpacked/res_res/str.res \
      --out work/mod/res_res/str.res \
      --sheet work/mod/str_en_preview.png

* Only the English block (records 430..644, see tools/en_strings.py) is replaced;
  the other 7 languages keep their stock bitmaps.
* Each string keeps its record id and height; width becomes the rendered text width.
  h >= 20 -> raylib DrawText(fontSize=20) (2x), h < 20 -> fontSize=10 (1x),
  vertically centred in the original cell.
* Per-record CRCs are recomputed:
    rec[0:2] = crc16_xmodem(rec[2:20])   (record header crc)
    rec[2:4] = crc16_xmodem(rle_data)    (checked by the firmware string reader @0x040648c0)
  The file header (0x00..0x1b) is copied unchanged: open_str_file (0x04036c50) only checks 'RU21'.
"""
import argparse
import os
import struct
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_str_res as sr      # noqa: E402
import raylib_font as rf     # noqa: E402
from en_strings import EN_STRINGS  # noqa: E402
from jl_unpack import crc16_xmodem  # noqa: E402


def render_cell_raylib(text: str, h: int):
    scale = 2 if h >= 20 else 1
    w, gh, px = rf.render(text, scale)
    yoff = (h - gh) // 2 + 1  # +1: match stock baseline
    cell = [[0] * w for _ in range(h)]
    for y in range(gh):
        if 0 <= y + yoff < h:
            cell[y + yoff] = px[y][:]
    return w, cell


render_cell = render_cell_raylib


def ttf_renderer(ttf: str, size: int, small_size: int, max_w: int = 420):
    """Cell renderer for a TTF: `size` for normal (>=20 px) cells, `small_size` for 16 px cells.
    Characters the font lacks are transliterated (ñ->n, ç->c) so nothing renders blank."""
    import ttf_font as tf
    import unicodedata
    ttf = os.path.expanduser(ttf)

    def cell(text: str, h: int):
        sz = size if h >= 20 else small_size
        if not tf.has_glyphs(ttf, sz, text):
            text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
        w, px = tf.render(text, ttf, sz, h)
        if w > max_w and sz != small_size:      # long dialog text: drop to the small size
            w, px = tf.render(text, ttf, small_size, h)
        return w, px
    return cell


# USB mode-selection screen strings: Mass Storage, PC Camera, REC_mode
MODE_MENU_IDX = (510, 511, 531)


def build(stock: bytes, strings: dict, render_cell=render_cell, overrides: dict | None = None) -> tuple[bytes, dict]:
    """overrides: {record index: render_cell function} to use a different font for specific strings."""
    overrides = overrides or {}
    recs = sr.parse(stock)
    n = len(recs)
    table_end = sr.REC_BASE + sr.REC_SIZE * n
    assert recs[0]["off"] == table_end, "unexpected gap between record table and data"

    header = bytearray(stock[:sr.REC_BASE])
    table = bytearray()
    data = bytearray()
    bitmaps = {}
    for r in recs:
        text = strings.get(r["idx"])
        if text is None:
            w, h = r["w"], r["h"]
            blob = stock[r["off"]: r["off"] + r["size"]]
        else:
            h = r["h"]
            w, cell = overrides.get(r["idx"], render_cell)(text, h)
            blob = sr.rle_encode(sr.pack_bitmap(cell))
            bitmaps[r["idx"]] = (text, w, h, cell)
        off = table_end + len(data)
        body = struct.pack("<HHHHHII", crc16_xmodem(blob), 1, r["id"], w, h, len(blob), off)
        rec = struct.pack("<H", crc16_xmodem(body)) + body
        table += rec
        data += blob
    return bytes(header + table + data), bitmaps


def verify(out: bytes, stock: bytes, strings: dict):
    a, b = sr.parse(out), sr.parse(stock)
    assert len(a) == len(b)
    for ra, rb in zip(a, b):
        rec = out[sr.REC_BASE + sr.REC_SIZE * ra["idx"]:][:sr.REC_SIZE]
        assert struct.unpack_from("<H", rec, 0)[0] == crc16_xmodem(rec[2:]), ra
        blob = out[ra["off"]: ra["off"] + ra["size"]]
        assert struct.unpack_from("<H", rec, 2)[0] == crc16_xmodem(blob), ra
        assert ra["id"] == rb["id"] and ra["h"] == rb["h"]
        sr.bitmap(out, ra)  # decodes to exactly pages*w bytes
        if strings.get(ra["idx"]) is None:
            assert blob == stock[rb["off"]: rb["off"] + rb["size"]]


def write_sheet(path: str, stock: bytes, out: bytes, idxs, label: str = "raylib default font"):
    """Side-by-side stock vs new preview (white text on menu grey)."""
    rs, ro = sr.parse(stock), sr.parse(out)
    colw, rowh = 440, 36
    W, H = colw * 2 + 50, rowh * len(idxs) + 30
    bg, fg = (96, 96, 96), (255, 255, 255)
    buf = bytearray(bytes(bg) * (W * H))

    def blit(px, x0, y0):
        for y, row in enumerate(px):
            for x, v in enumerate(row[:colw - 10]):
                if v:
                    i = ((y0 + y) * W + x0 + x) * 3
                    buf[i:i + 3] = bytes(fg)

    for row, k in enumerate(idxs):
        y0 = 30 + row * rowh
        blit(sr.bitmap(stock, rs[k]), 50, y0)
        blit(sr.bitmap(out, ro[k]), 50 + colw, y0)
    cmd = ["magick", "-size", f"{W}x{H}", "-depth", "8", "rgb:-", "-fill", "yellow", "-pointsize", "12",
           "-annotate", "+50+18", "stock", "-annotate", f"+{50 + colw}+18", label]
    for row, k in enumerate(idxs):
        cmd += ["-annotate", f"+4+{30 + row * rowh + 16}", str(k)]
    subprocess.run(cmd + [path], input=bytes(buf), check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="inp", default="work/unpacked/res_res/str.res")
    ap.add_argument("--out", required=True)
    ap.add_argument("--sheet", default=None, help="PNG preview (stock vs new) of the English block")
    ap.add_argument("--ttf", default=None, help="use a TTF instead of raylib's default font")
    ap.add_argument("--size", type=int, default=None, help="TTF point size for normal (24/32 px) cells")
    ap.add_argument("--small-size", type=int, default=None, help="TTF point size for 16 px cells")
    ap.add_argument("--mode-menu-raylib", action="store_true",
                    help="keep raylib's default font for the USB mode-selection strings (Mass Storage/PC Camera/REC_mode)")
    a = ap.parse_args()

    stock = open(a.inp, "rb").read()
    if a.ttf:
        if not (a.size and a.small_size):
            ap.error("--ttf needs --size and --small-size (use grid-exact sizes for pixel fonts)")
        cell_fn = ttf_renderer(a.ttf, a.size, a.small_size)
        label = f"{os.path.splitext(os.path.basename(a.ttf))[0]} {a.size}pt"
    else:
        cell_fn, label = render_cell_raylib, "raylib default font"
    overrides = {i: render_cell_raylib for i in MODE_MENU_IDX} if a.mode_menu_raylib else {}
    if overrides:
        label += " + raylib (mode menu)"
    out, _ = build(stock, EN_STRINGS, cell_fn, overrides)
    verify(out, stock, EN_STRINGS)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    open(a.out, "wb").write(out)
    print(f"str.res: {len(stock)} -> {len(out)} bytes ({len(out) - len(stock):+d}); verified")
    if a.sheet:
        idxs = [k for k, t in sorted(EN_STRINGS.items()) if t is not None]
        write_sheet(a.sheet, stock, out, idxs, label)
        print(f"preview -> {a.sheet}")


if __name__ == "__main__":
    main()
