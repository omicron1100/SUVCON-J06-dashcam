#!/usr/bin/env python3
"""
Build unified Noto Sans Medium fonts for res.res (str.res + ascii.res + menu.res HUD digits)
and bake them together with the Flat UI (tools/jl_flat_ui.py) into a single verified 2 MiB flash image.

  python3 tools/jl_noto_fonts.py \
      --base-flash work/mod/final/flash.bin \
      --out-flash  work/mod/final/flash_flat_noto.bin
"""
import argparse
import functools
import hashlib
import os
import struct
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import en_strings          # noqa: E402
import jl_flat_ui as F     # noqa: E402
import jl_menu_font as MF  # noqa: E402
import jl_menu_res as M    # noqa: E402
import jl_str_res as sr    # noqa: E402

DEFAULT_NOTO_LATIN = "/usr/share/fonts/noto/NotoSans-Medium.ttf"
DEFAULT_NOTO_CJK = "/usr/share/fonts/noto-cjk/NotoSansCJK-Medium.ttc"

# Language-name entries inside the English block (records 493..495 were stock CJK/Cyrillic)
EXTRA_EN_STRINGS = {
    493: "日本語",
    494: "Русский",
    495: "简体中文",
}


@functools.lru_cache(maxsize=None)
def _raster_1bpp(ttf: str, pt: int, text: str, canvas_w: int = 1200, canvas_h: int = 72, baseline: int = 52):
    lbl = text.replace("\\", "\\\\").replace("%", "%%")
    if lbl.startswith("@"):
        lbl = "\\" + lbl
    raw = subprocess.check_output([
        "magick", "-size", f"{canvas_w}x{canvas_h}", "xc:black", "+antialias",
        "-font", ttf, "-pointsize", str(pt), "-fill", "white",
        "-annotate", f"+8+{baseline}", lbl, "-depth", "8", "gray:-",
    ])
    return [[1 if raw[y * canvas_w + x] >= 128 else 0 for x in range(canvas_w)] for y in range(canvas_h)]


@functools.lru_cache(maxsize=None)
def _cap_bounds(ttf: str, pt: int, ref: str):
    px = _raster_1bpp(ttf, pt, ref, canvas_w=240)
    rows = [y for y in range(len(px)) if any(px[y])]
    return rows[0], rows[-1]


def render_noto_cell(text: str, h: int, latin_ttf: str, cjk_ttf: str,
                     size: int = 22, cjk_size: int = 20, small_size: int = 15, max_w: int = 420):
    """Render text to a 1bpp cell of height h with optical cap-height centering."""
    is_cjk = any("\u3000" <= ch <= "\u9fff" for ch in text)
    ttf = cjk_ttf if is_cjk else latin_ttf
    pt = (cjk_size if is_cjk else size) if h >= 20 else small_size
    ref = "日本語" if is_cjk else "HM"

    def _do(cur_pt):
        px = _raster_1bpp(ttf, cur_pt, text)
        H_CAN = len(px)
        W_CAN = len(px[0])
        cols = [x for x in range(W_CAN) if any(px[y][x] for y in range(H_CAN))]
        if not cols:
            return 1, [[0] for _ in range(h)]
        x0, x1 = cols[0], cols[-1]
        ink_rows = [y for y in range(H_CAN) if any(px[y][x0:x1 + 1])]
        ink_top, ink_bot = ink_rows[0], ink_rows[-1]
        cap_top, cap_bot = _cap_bounds(ttf, cur_pt, ref)
        cap_h = cap_bot - cap_top + 1
        y0 = cap_top - (h - cap_h) // 2
        if ink_bot - y0 >= h:
            y0 = ink_bot - h + 1
        if ink_top - y0 < 0:
            y0 = ink_top
        cell = [px[y][x0:x1 + 1] if 0 <= y < H_CAN else [0] * (x1 - x0 + 1) for y in range(y0, y0 + h)]
        return x1 - x0 + 1, cell

    w, cell = _do(pt)
    if w > max_w and pt != small_size:
        w, cell = _do(small_size)
    return w, cell


# ---------------------------------------------------------------- str.res builder
def build_noto_str_res(stock_str: bytes, latin_ttf: str, cjk_ttf: str,
                       size: int = 22, cjk_size: int = 20, small_size: int = 15) -> bytes:
    from jl_unpack import crc16_xmodem
    strings = dict(en_strings.EN_STRINGS)
    strings.update(EXTRA_EN_STRINGS)

    def cell_fn(text, h):
        return render_noto_cell(text, h, latin_ttf, cjk_ttf, size=size, cjk_size=cjk_size, small_size=small_size)

    recs = sr.parse(stock_str)
    table_end = sr.REC_BASE + sr.REC_SIZE * len(recs)
    header = bytearray(stock_str[:sr.REC_BASE])
    table = bytearray()
    data = bytearray()
    seen: dict[bytes, int] = {}
    for r in recs:
        text = strings.get(r["idx"])
        if text is None:
            w, h = r["w"], r["h"]
            blob = stock_str[r["off"]:r["off"] + r["size"]]
        else:
            h = r["h"]
            w, cell = cell_fn(text, h)
            blob = sr.rle_encode(sr.pack_bitmap(cell))
        # Deduplicate identical RLE blobs (saves ~55 KB across shared numbers/letters/strings)
        off = seen.get(blob)
        if off is None:
            off = table_end + len(data)
            seen[blob] = off
            data += blob
        body = struct.pack("<HHHHHII", crc16_xmodem(blob), 1, r["id"], w, h, len(blob), off)
        table += struct.pack("<H", crc16_xmodem(body)) + body
    out = bytes(header + table + data)
    MF.verify(out, stock_str, strings)
    return out


# ---------------------------------------------------------------- ascii.res builder
def build_noto_ascii_res(stock_ascii: bytes, latin_ttf: str, pt: int = 15) -> bytes:
    """Rebuild 16px variable-width column-paged 1bpp ascii.res (128 ASCII entries)."""
    # Format: u16_le height (16), then 128 x {u8 w, u8 nbytes, u16_be off}, then glyph data.
    cap_top, cap_bot = _cap_bounds(latin_ttf, pt, "HM")
    cap_h = cap_bot - cap_top + 1
    base_y0 = cap_top - (16 - cap_h) // 2

    glyphs = {}
    for code in range(128):
        if code < 32 or code == 127:
            # Copy control chars verbatim from stock
            w, nb, off = struct.unpack_from(">BBH", stock_ascii, 2 + code * 4)
            glyphs[code] = (w, stock_ascii[off:off + nb])
        elif code == 32:
            # Space: 5px blank
            glyphs[code] = (5, b"\x00" * 10)
        else:
            ch = chr(code)
            px = _raster_1bpp(latin_ttf, pt, ch, canvas_w=64)
            H_CAN = len(px)
            cols = [x for x in range(64) if any(px[y][x] for y in range(H_CAN))]
            if not cols:
                glyphs[code] = (5, b"\x00" * 10)
                continue
            x0, x1 = cols[0], cols[-1]
            ink_rows = [y for y in range(H_CAN) if any(px[y][x0:x1 + 1])]
            y0 = base_y0
            if ink_rows[-1] - y0 >= 16:
                y0 = ink_rows[-1] - 15
            if ink_rows[0] - y0 < 0:
                y0 = ink_rows[0]
            # Add 1px right sidebearing for crisp kerning
            gw = (x1 - x0 + 1) + 1
            gw = min(gw, 16)
            grid = []
            for y in range(y0, y0 + 16):
                row = (px[y][x0:x1 + 1] if 0 <= y < H_CAN else [0] * (x1 - x0 + 1)) + [0]
                grid.append(row[:gw])
            # Pack 2 column pages of 8 rows (bit 0 = top)
            blob = bytearray(gw * 2)
            for x in range(gw):
                b0 = 0
                b1 = 0
                for bit in range(8):
                    if grid[bit][x]:
                        b0 |= 1 << bit
                    if grid[8 + bit][x]:
                        b1 |= 1 << bit
                blob[x] = b0
                blob[gw + x] = b1
            glyphs[code] = (gw, bytes(blob))

    table = bytearray(struct.pack("<H", 16))
    data = bytearray()
    data_base = 2 + 128 * 4
    # Deduplicate identical blobs (like blank glyphs) to keep file compact
    seen = {}
    for code in range(128):
        w, blob = glyphs[code]
        if blob in seen:
            off = seen[blob]
        else:
            off = data_base + len(data)
            seen[blob] = off
            data += blob
        table += struct.pack(">BBH", w, len(blob), off)
    out = bytes(table + data)
    assert len(out) <= 4096, f"ascii.res unexpectedly large: {len(out)}"
    return out


# ---------------------------------------------------------------- menu.res HUD 11x18 digits
HUD_DIGITS = {
    0: {
        **{0x4801 + i: (str(i), "white") for i in range(10)},
        0x480C: (":", "white"), 0x480F: (":", "white"),
        0x480D: (":", "red"),   0x480E: (":", "red"),
        **{0x4846 + i: (str(i), "red") for i in range(10)},
        0x4851: ("/", "white"), 0x4852: ("/", "white"),
    },
    1: {
        **{0x4801 + i: (str(i), "white") for i in range(10)},
        0x480C: (":", "white"), 0x480D: (":", "white"),
        0x484E: ("/", "white"), 0x484F: ("/", "white"),
    },
    2: {
        0x4801: ("0", "white"), 0x4802: ("1", "white"), 0x4803: ("2", "white"),
        0x4805: ("3", "white"), 0x4806: ("4", "white"), 0x4808: ("5", "white"),
        0x4809: ("6", "white"), 0x480A: ("7", "white"), 0x480B: ("8", "white"),
        0x480D: ("9", "white"),
        0x480F: (":", "white"), 0x4811: (":", "white"),
        0x4810: (":", "red"),   0x4812: (":", "red"),
        **{0x4834 + i: (str(i), "red") for i in range(10)},
    },
}


def closest_pal_idx(pal, rgb):
    best_i, best_d = 1, 10**9
    r0, g0, b0 = rgb
    for i in range(1, len(pal)):
        r, g, b = pal[i]
        d = (r - r0) ** 2 + (g - g0) ** 2 + (b - b0) ** 2
        if d < best_d:
            best_d, best_i = d, i
    return best_i


def patch_menu_hud_digits(menu_res: bytes, latin_ttf: str, pt: int = 19) -> bytes:
    """Replace 11x18 white/red HUD digits in menu.res Pages 0, 1, 2 with Noto Sans Medium."""
    m = menu_res
    for pid, mapping in HUD_DIGITS.items():
        pal, _ = M.find_image(m, pid, 0x4801)
        # Pick crisp 2-level (solid + soft AA edge) palette indices so every glyph compresses tiny
        w_hi = closest_pal_idx(pal, (255, 255, 255))
        w_mid = closest_pal_idx(pal, (165, 165, 165))
        r_hi = closest_pal_idx(pal, (245, 50, 50))
        r_mid = closest_pal_idx(pal, (150, 45, 45))

        for iid, (ch, tone) in mapping.items():
            _, im = M.find_image(m, pid, iid)
            assert (im["w"], im["h"]) == (11, 18)
            hi, mid = (w_hi, w_mid) if tone == "white" else (r_hi, r_mid)
            # Try AA 2-level first; if compressed blob ever exceeds tiny stock slot (e.g. '1' = 61B), fall back to 1-level crisp
            raw = subprocess.check_output([
                "magick", "-size", "11x18", "xc:black",
                "-font", latin_ttf, "-pointsize", str(pt), "-fill", "white",
                "-gravity", "Center", "-annotate", "+0+0", ch,
                "-depth", "8", "gray:-",
            ])
            px2 = bytes(hi if v >= 145 else (mid if v >= 68 else 0) for v in raw)
            blob2 = M.qlz3_compress(px2)
            if len(blob2) <= im["size"]:
                px = px2
            else:
                px = bytes(hi if v >= 120 else 0 for v in raw)
            m = F.replace_image_verified(m, pid, iid, px)
    return m


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-flash", required=True)
    ap.add_argument("--unpacked-dir", default="work/unpacked")
    ap.add_argument("--latin-ttf", default=DEFAULT_NOTO_LATIN)
    ap.add_argument("--cjk-ttf", default=DEFAULT_NOTO_CJK)
    ap.add_argument("--size", type=int, default=22)
    ap.add_argument("--cjk-size", type=int, default=20)
    ap.add_argument("--small-size", type=int, default=15)
    ap.add_argument("--hud-size", type=int, default=19)
    ap.add_argument("--out-menu-res", default="work/mod/final/menu_flat_noto.res")
    ap.add_argument("--out-str-res", default="work/mod/final/str_noto.res")
    ap.add_argument("--out-ascii-res", default="work/mod/final/ascii_noto.res")
    ap.add_argument("--out-flash", default="work/mod/final/flash_flat_noto.bin")
    a = ap.parse_args()

    base = open(a.base_flash, "rb").read()
    assert len(base) == 0x200000

    stock_menu = open(os.path.join(a.unpacked_dir, "res_res", "menu.res"), "rb").read()
    stock_str = open(os.path.join(a.unpacked_dir, "res_res", "str.res"), "rb").read()
    stock_ascii = open(os.path.join(a.unpacked_dir, "res_res", "ascii.res"), "rb").read()

    # 1. Flat UI + microSD/webcam icons
    colors = {
        "bg": F.parse_hex_rgb("#262A33"),
        "bar": F.parse_hex_rgb("#1A1D24"),
        "accent": F.parse_hex_rgb("#2563EB"),
        "border": F.parse_hex_rgb("#3B82F6"),
        "usb_bg": F.parse_hex_rgb("#161920"),
        "usb_btn": F.parse_hex_rgb("#323846"),
        "dialog_bg": F.parse_hex_rgb("#1E222B"),
        "icon_fg": F.parse_hex_rgb("#E8ECF2"),
        "icon_sub": F.parse_hex_rgb("#94A3B8"),
    }
    flat_menu, _ = F.build_flat_menu_res(stock_menu, colors)

    # 2. Noto Sans Medium HUD digits inside menu.res
    flat_menu = patch_menu_hud_digits(flat_menu, a.latin_ttf, pt=a.hud_size)
    # Re-verify ALL 250 images in menu.res with chunked copy
    cnt = 0
    for pid, _, imgs in M.pages(flat_menu):
        for im in imgs:
            blob = flat_menu[im["off"]:im["off"] + im["size"]]
            assert M.qlz3_decompress(blob) == F.qlz3_decompress_fast_chunked(blob)
            cnt += 1
    print(f"menu.res: {len(flat_menu)} B ({cnt} images chunked-decode verified)")

    # 3. Noto Sans Medium str.res (English + JP/RU/SC language entries)
    noto_str = build_noto_str_res(stock_str, a.latin_ttf, a.cjk_ttf,
                                  size=a.size, cjk_size=a.cjk_size, small_size=a.small_size)
    print(f"str.res:  {len(stock_str)} -> {len(noto_str)} B ({len(noto_str) - len(stock_str):+d}; CRCs verified)")

    # 4. Noto Sans Medium ascii.res
    noto_ascii = build_noto_ascii_res(stock_ascii, a.latin_ttf, pt=a.small_size)
    print(f"ascii.res: {len(stock_ascii)} -> {len(noto_ascii)} B ({len(noto_ascii) - len(stock_ascii):+d})")

    for path, data in [
        (a.out_menu_res, flat_menu),
        (a.out_str_res, noto_str),
        (a.out_ascii_res, noto_ascii),
    ]:
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            open(path, "wb").write(data)
            print(f"wrote {path}")

    # 5. Bake all three into res.res inside 2 MiB flash image
    img = M.bake(base, a.unpacked_dir, {
        "menu.res": flat_menu,
        "str.res": noto_str,
        "ascii.res": noto_ascii,
    })
    os.makedirs(os.path.dirname(os.path.abspath(a.out_flash)), exist_ok=True)
    open(a.out_flash, "wb").write(img)
    print(f"wrote {a.out_flash}  sha256 {hashlib.sha256(img).hexdigest()[:16]}")


if __name__ == "__main__":
    main()
