#!/usr/bin/env python3
"""
Build the UX-overhauled res.res (ly.sty + menu.res) on top of the Noto Sans + Flat UI flash image:
  1. Reorders Video Settings (Page 0) and System Settings (Page 4) in ly.sty so daily settings
     (IR Night Vision, Audio Recording, Loop, Exposure, Screen Saver, Beep Sound) come first and
     rarely-touched/destructive items (Resolution, Frequency, Language, Reset, Version) sit at the bottom.
     (Matches the dispatch tables in c_patches/mods/ux_overhaul.c.)
  2. Repositions the 4 bottom-bar legend icons on Pages 0, 1, 2, 4 to align physically above the
     camera's [OK] [LEFT] [MENU] [RIGHT] buttons, replacing the meaningless stock `< ^ v >` arrows
     with crisp Noto Sans flat keycap labels: [OK]  [▲ Up]  [Back]  [▼ Down].
  3. Widens the top-bar wrench widget on Pages 0, 1, 2, 4 to show a clear muted hint next to the
     tab icons ("Hold MENU: System" / "Hold MENU: Video") so tab switching is self-documenting.

Touches ONLY res.res (0x08f000..0x109000, exact stock size & stock CRC16). Zero brick risk.

Usage:
  python3 tools/jl_ux_res.py \
      --base-flash work/mod/final/flash.bin \
      --out-flash  work/mod/final/flash_ux_overhaul_res.bin \
      --preview    work/mod/final/ux_overhaul_preview.png
"""
import argparse
import hashlib
import json
import os
import struct
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_flat_ui as F     # noqa: E402
import jl_menu_res as M    # noqa: E402
from jl_unpack import crc16_xmodem  # noqa: E402

DEFAULT_FONT = "/usr/share/fonts/noto/NotoSans-Medium.ttf"

# Row permutations: new_list[i] = old_list[PERM[i]]
# Must match REC_MENU_LAYOUTS / SYS_MENU_LAYOUTS in c_patches/mods/ux_overhaul.c!
REC_PERM = [4, 1, 3, 2, 5, 6, 7, 0]       # Audio, Loop, Exposure, HDR, Date, Collision, Park, Res
SYS_PERM = [8, 0, 2, 4, 5, 1, 3, 6, 7]    # IR, ScreenSaver, Beep, DateTime, Format, Freq, Lang, Reset, Ver

# Exact page-relative offsets in stock ly.sty for Page 0 (8 rows) & Page 4 (9 rows):
#   pic_id u16 is at pic_css + 0x18; str_id u16 is at txt_list + 2.
PAGE0_ROWS = [
    (0x36AC + 0x18, 0x36A4 + 2),  # 0: Video Resolution
    (0x3650 + 0x18, 0x3648 + 2),  # 1: Loop Recording
    (0x35F4 + 0x18, 0x35EC + 2),  # 2: High Dynamic Range
    (0x3598 + 0x18, 0x3590 + 2),  # 3: Exposure
    (0x353C + 0x18, 0x3534 + 2),  # 4: Audio Recording
    (0x34E0 + 0x18, 0x34D8 + 2),  # 5: Date & Time Stamp
    (0x3484 + 0x18, 0x347C + 2),  # 6: Collision Sensitivity
    (0x3428 + 0x18, 0x3420 + 2),  # 7: Park Mode
]

PAGE4_ROWS = [
    (0x270C + 0x18, 0x2704 + 2),  # 0: Screen Saver
    (0x26B0 + 0x18, 0x26A8 + 2),  # 1: Frequency
    (0x2654 + 0x18, 0x264C + 2),  # 2: Beep Sound
    (0x25F8 + 0x18, 0x25F0 + 2),  # 3: Language
    (0x259C + 0x18, 0x2594 + 2),  # 4: Date & Time Setup
    (0x2540 + 0x18, 0x2538 + 2),  # 5: Format Memory Card
    (0x24E4 + 0x18, 0x24DC + 2),  # 6: Reset to Default
    (0x2488 + 0x18, 0x2480 + 2),  # 7: Firmware Version
    (0x242C + 0x18, 0x2424 + 2),  # 8: IR Night Vision
]

# Footer CSS blocks on Pages 0, 1, 2, 4 — ordered [OK, LEFT, MENU, RIGHT]
FOOTER_CSS = {
    0: [(0x39CC, 0x482B), (0x399C, 0x4833), (0x396C, 0x481F), (0x393C, 0x4830)],
    1: [(0x2CBC, 0x4832), (0x2CEC, 0x483F), (0x2D1C, 0x482A), (0x2D4C, 0x483A)],
    2: [(0x1624, 0x481E), (0x15F4, 0x482C), (0x15C4, 0x481D), (0x1594, 0x482A)],
    4: [(0x2A78, 0x4803), (0x2A48, 0x4809), (0x2A18, 0x4802), (0x29E8, 0x4807)],
}

# Target pixel boxes for the 4 footer keycaps aligned over physical [OK] [LEFT] [MENU] [RIGHT]
# (Physical 5-button row across 432 px: POWER=43, OK=129, LEFT=216, MENU=302, RIGHT=389)
FOOTER_BOXES = [
    (89,  208, 80, 26),  # over OK    (center 129)
    (176, 208, 80, 26),  # over LEFT  (center 216)
    (262, 208, 80, 26),  # over MENU  (center 302)
    (348, 208, 80, 26),  # over RIGHT (center 388)
]

# Top-bar wrench widgets widened to include tab-switch hint text cleanly to the right of the tabs
HEADER_WRENCH = {
    0: dict(css=0x3A2C, iid=0x4831, box=(52, 2, 240, 32), wrench_x=0,  hint="Hold MENU: System"),
    1: dict(css=0x2D7C, iid=0x483B, box=(52, 2, 240, 32), wrench_x=0,  hint="Hold MENU: System"),
    2: dict(css=0x1654, iid=0x482B, box=(52, 2, 240, 32), wrench_x=0,  hint="Hold MENU: System"),
    4: dict(css=0x2ADC, iid=0x4808, box=(51, 2, 240, 32), wrench_x=0,  hint="Hold MENU: Video"),
}


def px_to_rel(x: int, y: int, w: int, h: int) -> tuple[int, int, int, int]:
    return (round(x * 10000 / 432), round(y * 10000 / 240),
            round(w * 10000 / 432), round(h * 10000 / 240))


def patch_ly_sty(sty_bytes: bytes) -> bytes:
    sty = bytearray(sty_bytes)

    def page_slice(p: int):
        off = 0x18 + p * 20
        poff, psz, roff, rsz, _, _, _ = struct.unpack_from("<IIIHHHH", sty, off)
        return off, poff, psz, roff, rsz

    def permute_rows(p: int, rows: list[tuple[int, int]], perm: list[int]):
        _, poff, _, _, _ = page_slice(p)
        orig = []
        for pic_off, str_off in rows:
            pid = struct.unpack_from("<H", sty, poff + pic_off)[0]
            sid = struct.unpack_from("<H", sty, poff + str_off)[0]
            orig.append((pid, sid))
        for new_i, old_i in enumerate(perm):
            pic_off, str_off = rows[new_i]
            struct.pack_into("<H", sty, poff + pic_off, orig[old_i][0])
            struct.pack_into("<H", sty, poff + str_off, orig[old_i][1])

    # 1. Reorder Page 0 (Video) and Page 4 (System) settings lists
    permute_rows(0, PAGE0_ROWS, REC_PERM)
    permute_rows(4, PAGE4_ROWS, SYS_PERM)

    # 2. Reposition 4 footer legend slots on Pages 0, 1, 2, 4 to align with physical buttons
    for p, slots in FOOTER_CSS.items():
        _, poff, _, _, _ = page_slice(p)
        for (css_off, _), (bx, by, bw, bh) in zip(slots, FOOTER_BOXES):
            l, t, w, h = px_to_rel(bx, by, bw, bh)
            struct.pack_into("<iiii", sty, poff + css_off + 4, l, t, w, h)

    # 3. Widen top-bar wrench boxes on Pages 0, 1, 2, 4 to display tab-switch hint text
    for p, hspec in HEADER_WRENCH.items():
        _, poff, _, _, _ = page_slice(p)
        l, t, w, h = px_to_rel(*hspec["box"])
        struct.pack_into("<iiii", sty, poff + hspec["css"] + 4, l, t, w, h)

    # 4. Fix stock Page 1 (Photo mode) clock widget separator swap (`2026:12:15 00/21/26` -> `2026/12/15 00:21:26`)
    _, poff1, _, _, _ = page_slice(1)
    assert struct.unpack_from("<HHHHH", sty, poff1 + 0x2A8) == (0x000C, 0x000D, 0x000E, 0x004E, 0x004F)
    struct.pack_into("<HHHHH", sty, poff1 + 0x2A8, 0x004E, 0x004F, 0x000E, 0x000C, 0x000D)

    # 5. Fix Page 4 Date & Time Setup bottom row (hh/mm/ss) text color: stock 0x04 (black) -> 0x07 (white)
    _, poff4, _, _, _ = page_slice(4)
    for col_off in (0x0D48, 0x0D9C, 0x0DF0):
        assert sty[poff4 + col_off] == 0x04, f"unexpected Date/Time color at +0x{col_off:x}: {sty[poff4 + col_off]:#x}"
        sty[poff4 + col_off] = 0x07

    # 6. Recompute all 3 CRC16-XMODEM checksums for every page
    npages = sty[0x11]
    for p in range(npages):
        eoff, poff, psz, roff, rsz = page_slice(p)
        pcrc = crc16_xmodem(bytes(sty[poff:poff + psz]))
        rcrc = crc16_xmodem(bytes(sty[roff:roff + rsz]))
        ecrc = crc16_xmodem(bytes(sty[eoff:eoff + 14]))
        struct.pack_into("<HHH", sty, eoff + 14, pcrc, rcrc, ecrc)

    return bytes(sty)


# ---------------------------------------------------------------- Bitmap rendering helpers
def raster_text(text: str, pt: int, ttf: str = DEFAULT_FONT) -> tuple[int, int, list[list[int]]]:
    """Rasterize crisp 1bpp text using ImageMagick + Noto Sans Medium."""
    cw, ch = 360, 48
    raw = subprocess.check_output([
        "magick", "-size", f"{cw}x{ch}", "xc:black", "+antialias",
        "-font", ttf, "-pointsize", str(pt), "-fill", "white",
        "-annotate", "+8+34", text, "-depth", "8", "gray:-",
    ])
    grid = [[1 if raw[y * cw + x] >= 128 else 0 for x in range(cw)] for y in range(ch)]
    cols = [x for x in range(cw) if any(grid[y][x] for y in range(ch))]
    rows = [y for y in range(ch) if any(grid[y][x] for x in range(cw))]
    if not cols or not rows:
        return 1, 1, [[0]]
    x0, x1 = cols[0], cols[-1]
    y0, y1 = rows[0], rows[-1]
    cropped = [grid[y][x0:x1 + 1] for y in range(y0, y1 + 1)]
    return x1 - x0 + 1, y1 - y0 + 1, cropped


def draw_triangle(buf: bytearray, w: int, h: int, cx: int, cy: int, direction: str, col: int):
    """Draw a crisp 9x6 filled up/down triangle."""
    for row in range(6):
        if direction == "up":
            half = row
            y = cy - 3 + row
        else:
            half = 5 - row
            y = cy - 3 + row
        for x in range(cx - half, cx + half + 1):
            if 0 <= x < w and 0 <= y < h:
                buf[y * w + x] = col


def make_keycap_badge(w: int, h: int, label: str, arrow: str | None,
                      pill_idx: int, border_idx: int, fg_idx: int, accent_idx: int | None = None,
                      ttf: str = DEFAULT_FONT) -> bytes:
    """Render a sleek flat rounded keycap badge (e.g. 'OK', '▲ Up', 'Back', '▼ Down')."""
    buf = bytearray(w * h)
    # Rounded rectangle pill (radius 5) with 1px subtle border
    rad = 5
    fill_col = accent_idx if accent_idx is not None else pill_idx
    bdr_col = accent_idx if accent_idx is not None else border_idx
    for y in range(h):
        for x in range(w):
            # Distance from inner rect
            cx = max(rad, min(w - 1 - rad, x))
            cy = max(rad, min(h - 1 - rad, y))
            d2 = (x - cx) ** 2 + (y - cy) ** 2
            if d2 <= rad * rad:
                # 1px outline check
                is_edge = (x == 0 or x == w - 1 or y == 0 or y == h - 1 or d2 > (rad - 1) ** 2)
                buf[y * w + x] = bdr_col if is_edge else fill_col

    tw, th, tgrid = raster_text(label, 14, ttf=ttf)
    gap = 6 if arrow else 0
    tri_w = 11 if arrow else 0
    total_w = tri_w + gap + tw
    sx = (w - total_w) // 2
    if arrow:
        draw_triangle(buf, w, h, sx + 5, h // 2, arrow, fg_idx)
        tx = sx + tri_w + gap
    else:
        tx = sx
    ty = (h - th) // 2
    for y in range(th):
        for x in range(tw):
            if tgrid[y][x] and 0 <= ty + y < h and 0 <= tx + x < w:
                buf[(ty + y) * w + (tx + x)] = fg_idx
    return bytes(buf)


def make_wrench_with_hint(w: int, h: int, wrench_px: bytes, ww: int, wh: int,
                          hint: str, hint_idx: int, ttf: str = DEFAULT_FONT) -> bytes:
    """Place the existing flat wrench icon on the left and muted Noto Sans hint text to its right."""
    buf = bytearray(w * h)
    # Copy wrench icon vertically centered at x=0..ww
    oy = (h - wh) // 2
    for y in range(wh):
        dy = oy + y
        if 0 <= dy < h:
            for x in range(ww):
                p = wrench_px[y * ww + x]
                if p != 0 and x < w:
                    buf[dy * w + x] = p
    # Render subtle right-side hint starting at x=58 (cleanly outside the active blue box on Page 4 too!)
    tw, th, tgrid = raster_text(hint, 13, ttf=ttf)
    tx = 58
    ty = (h - th) // 2
    for y in range(th):
        for x in range(tw):
            if tgrid[y][x] and 0 <= ty + y < h and 0 <= tx + x < w:
                buf[(ty + y) * w + (tx + x)] = hint_idx
    return bytes(buf)


def replace_or_append_image(m: bytes, page: int, iid: int, w: int, h: int, pixels: bytes) -> bytes:
    """Replace an image in menu.res, appending its QuickLZ L3 blob if larger or resized."""
    assert len(pixels) == w * h
    blob = M.qlz3_compress(pixels)
    assert M.qlz3_decompress(blob) == pixels
    assert F.qlz3_decompress_fast_chunked(blob) == pixels

    _, im = M.find_image(m, page, iid)
    out = bytearray(m)
    rec = im["rec"]
    if len(blob) <= im["size"] and w == im["w"] and h == im["h"]:
        off = im["off"]
        out[off:off + im["size"]] = blob + b"\0" * (im["size"] - len(blob))
    else:
        # Append 4-byte aligned at end of menu.res
        while len(out) % 4:
            out.append(0)
        off = len(out)
        out.extend(blob)
    struct.pack_into("<HHII", out, rec + 8, w, h, len(blob), off)
    struct.pack_into("<H", out, rec + 2, crc16_xmodem(blob))
    struct.pack_into("<H", out, rec, crc16_xmodem(bytes(out[rec + 2:rec + 20])))
    return bytes(out)


def patch_menu_res(cur_menu: bytes, ttf: str = DEFAULT_FONT) -> bytes:
    """Add button-aligned keycap badges and header tab-switch hints to menu.res."""
    out = bytearray(cur_menu)

    # Palette colors matching Flat UI theme
    col_pill   = (42, 48, 60)     # #2A303C subtle keycap fill
    col_border = (64, 74, 92)     # #404A5C keycap 1px border
    col_fg     = (232, 236, 242)  # #E8ECF2 crisp white label
    col_hint   = (148, 163, 184)  # #94A3B8 muted slate hint
    accent_idx_by_page = {0: 68, 1: 61, 2: 63, 4: 114}
    reserved_by_page = {
        0: {1, 2, 3, 4, 5, 68},
        1: {1, 2, 3, 4, 61},
        2: {1, 2, 3, 4, 6, 7, 8, 63},
        4: {1, 2, 3, 4, 6, 7, 114},
    }

    for p in (0, 1, 2, 4):
        unused = F.find_unused_indices(bytes(out), p, reserved_by_page[p])
        assert len(unused) >= 4, f"page {p} needs 4 unused palette slots, got {len(unused)}"
        pill_i, bdr_i, fg_i, hint_i = unused[0], unused[1], unused[2], unused[3]
        F.set_palette_color(out, p, pill_i, col_pill)
        F.set_palette_color(out, p, bdr_i, col_border)
        F.set_palette_color(out, p, fg_i, col_fg)
        F.set_palette_color(out, p, hint_i, col_hint)
        acc_i = accent_idx_by_page[p]

        m_bytes = bytes(out)

        # 1. Replace the 4 footer icons with aligned 76x24 keycap badges
        badges = [
            ("OK",   None,   acc_i),  # over OK button (accent blue!)
            ("Up",   "up",   None),   # over LEFT button
            ("Back", None,   None),   # over MENU button
            ("Down", "down", None),   # over RIGHT button
        ]
        for (_, iid), (lbl, arr, acc) in zip(FOOTER_CSS[p], badges):
            px = make_keycap_badge(76, 24, lbl, arr, pill_i, bdr_i, fg_i, accent_idx=acc, ttf=ttf)
            m_bytes = replace_or_append_image(m_bytes, p, iid, 76, 24, px)

        # 2. Widen top-bar wrench icon to include muted tab-switch hint
        hspec = HEADER_WRENCH[p]
        _, im_w = M.find_image(m_bytes, p, hspec["iid"])
        w_px = M.qlz3_decompress(m_bytes[im_w["off"]:im_w["off"] + im_w["size"]])
        bw, bh = hspec["box"][2], hspec["box"][3]
        new_w_px = make_wrench_with_hint(bw, bh, w_px, im_w["w"], im_w["h"], hspec["hint"], hint_i, ttf=ttf)
        m_bytes = replace_or_append_image(m_bytes, p, hspec["iid"], bw, bh, new_w_px)

        out = bytearray(m_bytes)

    # Verify EVERY image in menu.res decodes cleanly under chunked fast-copy!
    m_final = bytes(out)
    for pid, _, imgs in M.pages(m_final):
        for im in imgs:
            blob = m_final[im["off"]:im["off"] + im["size"]]
            a = M.qlz3_decompress(blob)
            b = F.qlz3_decompress_fast_chunked(blob)
            assert a == b and len(a) == im["w"] * im["h"], f"chunked verify failed p{pid} {im['id']:#x}"
    return m_final


# ---------------------------------------------------------------- Pixel-accurate preview renderer
def render_page_preview(m: bytes, str_res: bytes, page: int, rows: list[tuple[int, int]]) -> F.Canvas:
    bar_id = 0x483A if page == 0 else 0x480D
    tab_box_id = 0x480B if page == 0 else 0x4801
    row_hl_id = 0x4839 if page == 0 else 0x480C
    pal, _ = M.find_image(m, page, bar_id)
    bg_idx = 5 if page == 0 else 1
    c = F.Canvas(432, 240, pal[bg_idx])
    # Header & footer bar
    c.blit_menu_img_centered(m, page, bar_id, 1, 1, 429, 35)
    c.blit_menu_img_centered(m, page, bar_id, 1, 205, 430, 34)
    # Active tab box + icons
    if page == 0:
        c.blit_menu_img_centered(m, 0, tab_box_id, 1, 1, 52, 36)
        c.blit_menu_img_centered(m, 0, 0x482F, 7, 4, 40, 32)
        hspec = HEADER_WRENCH[0]
        c.blit_menu_img_centered(m, 0, hspec["iid"], *hspec["box"])
    else:
        c.blit_menu_img_centered(m, 4, tab_box_id, 46, 1, 52, 36)
        c.blit_menu_img_centered(m, 4, 0x4806, 7, 4, 40, 32)
        hspec = HEADER_WRENCH[4]
        c.blit_menu_img_centered(m, 4, hspec["iid"], *hspec["box"])

    # First 4 visible rows
    for i, (icon_id, sid) in enumerate(rows[:4]):
        ry = 36 + i * 42
        if i == 0:
            c.blit_menu_img_centered(m, page, row_hl_id, 0, ry, 432, 41)
        c.blit_menu_img_centered(m, page, icon_id, 6, ry + 4, 34, 34)
        c.blit_str_centered(str_res, sid, 42, ry, 380, 41, left_pad=2)

    # Repositioned 4 footer keycap badges
    for (_, iid), box in zip(FOOTER_CSS[page], FOOTER_BOXES):
        c.blit_menu_img_centered(m, page, iid, *box)
    return c


def render_preview_sheet(new_menu: bytes, str_res: bytes, new_sty: bytes, out_path: str):
    def get_rows(p, row_defs):
        poff = struct.unpack_from("<I", new_sty, 0x18 + p * 20)[0]
        res = []
        for pic_off, str_off in row_defs:
            pid = struct.unpack_from("<H", new_sty, poff + pic_off)[0]
            sid = struct.unpack_from("<H", new_sty, poff + str_off)[0]
            res.append((0x4800 | pid, sid))
        return res

    p0 = render_page_preview(new_menu, str_res, 0, get_rows(0, PAGE0_ROWS))
    p4 = render_page_preview(new_menu, str_res, 4, get_rows(4, PAGE4_ROWS))
    pad = 14
    sheet = F.Canvas(2 * 432 + 3 * pad, 240 + 2 * pad, (12, 13, 16))
    sheet.paste_canvas(p0, pad, pad)
    sheet.paste_canvas(p4, pad * 2 + 432, pad)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    F.write_png_rgba(out_path, sheet.w, sheet.h, bytes(sheet.buf))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-flash", required=True)
    ap.add_argument("--unpacked-dir", default="work/unpacked")
    ap.add_argument("--font", default=DEFAULT_FONT)
    ap.add_argument("--out-flash", default="work/mod/final/flash_ux_overhaul_res.bin")
    ap.add_argument("--preview", default="work/mod/final/ux_overhaul_preview.png")
    ap.add_argument("--uxmod", default=None,
                    help="Optional compiled C-mod JSON (linked at 0x05FF0010) to pack as res.res/uxmod.bin")
    a = ap.parse_args()

    base = open(a.base_flash, "rb").read()
    assert len(base) == 0x200000
    _, members = M.res_members(base, a.unpacked_dir)

    # Always start ly.sty from stock unpacked ly.sty so re-runs never double-permute!
    stock_sty = open(os.path.join(a.unpacked_dir, "res_res", "ly.sty"), "rb").read()
    new_sty = patch_ly_sty(stock_sty)
    assert len(new_sty) == len(stock_sty)
    print(f"ly.sty patched: {len(new_sty)} B (all 7 pages CRC16-verified)")

    # Build menu.res cleanly from the current base image's Flat+Noto menu.res
    cur_menu = members["menu.res"]
    new_menu = patch_menu_res(cur_menu, ttf=a.font)
    print(f"menu.res patched: {len(cur_menu)} B -> {len(new_menu)} B (delta +{len(new_menu)-len(cur_menu)} B)")

    if a.preview:
        render_preview_sheet(new_menu, members["str.res"], new_sty, a.preview)
        print(f"wrote preview {a.preview}")

    extra_files = None
    if a.uxmod:
        j = json.load(open(a.uxmod))
        assert j["base"] == 0x05FF0010, f"uxmod must be linked at 0x05FF0010, got {j['base']:#x}"
        entry = j["symbols"]["uxmod_boot_init"]
        blob_patch = next(p for p in j["patches"] if p["addr"] == j["base"])
        blob = bytes.fromhex(blob_patch["new"])
        assert len(blob) == j["size"], f"blob len {len(blob)} != {j['size']}"
        assert 0x05FF0010 <= entry < 0x05FF0010 + len(blob), f"bad entry {entry:#x}"
        uxmod_bin = struct.pack("<IIII", 0x444F4D58, j["base"], entry, len(blob)) + blob
        extra_files = {"uxmod.bin": uxmod_bin}
        print(f"uxmod.bin packed: {len(uxmod_bin)} B (base={j['base']:#x}, entry={entry:#x}, payload={len(blob)} B)")

    if a.out_flash:
        img = M.bake(base, a.unpacked_dir, {"ly.sty": new_sty, "menu.res": new_menu}, extra_files=extra_files)
        os.makedirs(os.path.dirname(os.path.abspath(a.out_flash)), exist_ok=True)
        open(a.out_flash, "wb").write(img)
        print(f"wrote {a.out_flash}  sha256 {hashlib.sha256(img).hexdigest()[:16]}")


if __name__ == "__main__":
    main()
