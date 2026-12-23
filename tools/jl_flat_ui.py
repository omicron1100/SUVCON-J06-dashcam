#!/usr/bin/env python3
"""
Apply a cohesive flat UI theme across all camera screens in res.res/menu.res (SUVCON / JieLi DV17).

Transforms every skeuomorphic / gradient / harsh-#0101ff chrome element across Pages 0-4:
  - Page 3 (USB Mode Select & USB Screens):
      * 0x4801 (432x54): unselected mode button (replaces glossy gray gradient with flat slate)
      * 0x4802 (432x54): selected mode button (replaces #0101ff + dark corners with flat accent)
      * 0x4803 (116x109), 0x4804 (116x54): flat monochrome PC Camera & Mass Storage icons
      * Palette idx 1: USB screen background (flat deep charcoal)
  - Pages 0, 1, 2, 4 (Video, Photo, Playback, System Settings Menus):
      * 1057x58 header & footer bars (replaces glossy gray gradients on all 4 pages with flat dark bar)
      * 1280x58 / 1280x48 selected row highlight bars (palette #0101ff -> flat accent blue)
      * 44x35 active tab highlight box (flat accent fill, clean square corners)
      * 212x125 submenu/popup dialog frames (crisp 2px flat square border, zero halo)
      * 31x22 / 22x31 footer navigation chevrons < ^ v > (crisp flat white, zero drop shadow)
      * Top-bar tab icons (clapperboard, camera, playback, wrench -> crisp flat white silhouettes)
      * Solid ly.sty palette colors: menu body background, modal dialog boxes, date/time boxes & border

All modified bitmaps are encoded with the camera-safe QuickLZ L3 encoder (offset >= 3, len <= 255)
and verified against the camera's chunked fast-copy decoder (4-byte stores, stride 3) before baking.

Usage:
  python3 tools/jl_flat_ui.py \\
      --base-flash work/mod/final/flash.bin \\
      --out-menu-res work/mod/final/menu_flat.res \\
      --out-flash work/mod/final/flash_flat_ui.bin \\
      --preview work/mod/final/flat_ui_preview.png
"""
import argparse
import hashlib
import math
import os
import struct
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_menu_res as M  # noqa: E402


def parse_hex_rgb(s: str) -> tuple[int, int, int]:
    s = s.strip().lstrip("#")
    assert len(s) == 6, f"expected #RRGGBB, got {s!r}"
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def qlz3_decompress_fast_chunked(src: bytes) -> bytes:
    """Simulate JieLi/QuickLZ X86/chunked memcpy_up (4-byte copy, stride 3) to catch
    overlapping-offset bugs that byte-wise Python decompression would miss."""
    flags = src[0]
    if flags & 2:
        clen, dlen = struct.unpack_from("<II", src, 1)
        s = 9
    else:
        clen, dlen = src[1], src[2]
        s = 3
    dst = bytearray(dlen + 8)
    d = 0
    last = dlen - 1
    cw = 1

    def f4(i):
        return int.from_bytes(src[i:i + 4].ljust(4, b"\0"), "little")

    while True:
        if cw == 1:
            cw = f4(s) | (1 << 31)
            s += 4
        fe = f4(s)
        if cw & 1:
            cw >>= 1
            if fe & 3 == 0:
                o, l, k = (fe & 0xFF) >> 2, 3, 1
            elif fe & 2 == 0:
                o, l, k = (fe & 0xFFFF) >> 2, 3, 2
            elif fe & 1 == 0:
                o, l, k = (fe & 0xFFFF) >> 6, ((fe >> 2) & 15) + 3, 2
            elif fe & 127 != 3:
                o, l, k = (fe >> 7) & 0x1FFFF, ((fe >> 2) & 0x1F) + 2, 3
            else:
                o, l, k = fe >> 15, ((fe >> 7) & 255) + 3, 4
            s += k
            src_p = d - o
            f = 0
            while True:
                dst[d + f:d + f + 4] = bytes(dst[src_p + f:src_p + f + 4])
                f += 3
                if f >= l:
                    break
            d += l
        elif d < last - 10:
            dst[d] = src[s]
            d += 1
            s += 1
            cw >>= 1
        else:
            while d <= last:
                if cw == 1:
                    s += 4
                    cw = 1 << 31
                dst[d] = src[s]
                d += 1
                s += 1
                cw >>= 1
            assert s == clen, f"chunked stream length {s} != {clen}"
            return bytes(dst[:dlen])


# ---------------------------------------------------------------- Palette helpers
def page_palette_offset(m: bytes, page: int) -> int:
    for p in range(struct.unpack_from("<I", m, 8)[0]):
        pid, poff = struct.unpack_from("<II", m, 16 + p * 8)
        if pid == page:
            _, loff, _ = struct.unpack_from("<III", m, poff + 0x18)
            return loff
    raise KeyError(f"page {page} not found")


def set_palette_color(m: bytearray, page: int, idx: int, rgb: tuple[int, int, int]) -> None:
    assert 1 <= idx <= 255, "never overwrite index 0 (transparent key)"
    loff = page_palette_offset(m, page)
    r, g, b = rgb
    m[loff + idx * 4:loff + idx * 4 + 4] = bytes((b, g, r, 0))


def find_unused_indices(m: bytes, page: int, reserved: set[int]) -> list[int]:
    used = set(reserved) | {0}
    for pid, _, imgs in M.pages(m):
        if pid == page:
            for im in imgs:
                used.update(M.qlz3_decompress(m[im["off"]:im["off"] + im["size"]]))
            break
    return [i for i in range(1, 256) if i not in used]


def replace_image_verified(m: bytes, page: int, iid: int, pixels: bytes) -> bytes:
    _, im = M.find_image(m, page, iid)
    assert len(pixels) == im["w"] * im["h"], f"pixel size mismatch for p{page} {iid:#x}"
    blob = M.qlz3_compress(pixels)
    assert M.qlz3_decompress(blob) == pixels, f"bytewise roundtrip failed p{page} {iid:#x}"
    assert qlz3_decompress_fast_chunked(blob) == pixels, f"chunked roundtrip failed p{page} {iid:#x}"
    assert len(blob) <= im["size"], (
        f"p{page} {iid:#x}: compressed {len(blob)} B > stock slot {im['size']} B"
    )
    return M.replace_image(m, page, iid, pixels)


# ---------------------------------------------------------------- Flat pixel-art generators
def make_solid(w: int, h: int, idx: int) -> bytes:
    return bytes([idx]) * (w * h)


def make_flat_border_box(w: int, h: int, border_idx: int, thickness: int = 2) -> bytes:
    """Crisp flat rectangular border with transparent (0) interior."""
    buf = bytearray(w * h)
    for y in range(h):
        for x in range(w):
            if x < thickness or x >= w - thickness or y < thickness or y >= h - thickness:
                buf[y * w + x] = border_idx
    return bytes(buf)


def make_flat_chevron(w: int, h: int, direction: str, fg_idx: int) -> bytes:
    """Crisp flat geometric chevron (<, >, ^, v) with zero blur or drop shadow."""
    buf = bytearray(w * h)

    def draw_segment(x0, y0, x1, y1, half_w):
        dx, dy = x1 - x0, y1 - y0
        seg_len2 = dx * dx + dy * dy
        for y in range(h):
            for x in range(w):
                t = max(0.0, min(1.0, ((x - x0) * dx + (y - y0) * dy) / seg_len2))
                px, py = x0 + t * dx, y0 + t * dy
                if math.hypot(x - px, y - py) <= half_w:
                    buf[y * w + x] = fg_idx

    hw = 1.65
    if direction == "down":     # 31x22
        draw_segment(5.5, 4.5, 15.0, 16.5, hw)
        draw_segment(24.5, 4.5, 15.0, 16.5, hw)
    elif direction == "up":     # 31x22
        draw_segment(5.5, 16.5, 15.0, 4.5, hw)
        draw_segment(24.5, 16.5, 15.0, 4.5, hw)
    elif direction == "left":   # 22x31
        draw_segment(16.5, 5.5, 4.5, 15.0, hw)
        draw_segment(16.5, 24.5, 4.5, 15.0, hw)
    elif direction == "right":  # 22x31
        draw_segment(4.5, 5.5, 16.5, 15.0, hw)
        draw_segment(4.5, 24.5, 16.5, 15.0, hw)
    else:
        raise ValueError(direction)
    return bytes(buf)


def flatten_tab_icon(stock_px: bytes, pal: list[tuple[int, int, int]], w: int, h: int,
                     fg_idx: int, kind: str) -> bytes:
    """Convert stock black-silhouette top-bar tab icons into crisp flat white icons with
    transparent cutouts (zero dark anti-aliasing fringes)."""
    buf = bytearray(w * h)
    if kind == "clapper":
        # Stock 43x32 clapperboard: dark body -> flat fg, white stripes & play triangle -> transparent cutout
        for y in range(h):
            for x in range(w):
                idx = stock_px[y * w + x]
                if idx == 0:
                    continue
                r, g, b = pal[idx]
                luma = 0.299 * r + 0.587 * g + 0.114 * b
                # Dark pixels of the stock clapperboard become crisp flat fg;
                # bright white stripes & center play triangle become transparent cutouts!
                if luma < 110:
                    buf[y * w + x] = fg_idx
        # Clean 2px top/bottom & 2px side margin so it breathes neatly inside 44x35 tab box
        for x in range(w):
            for y in (0, 1, h - 2, h - 1):
                buf[y * w + x] = 0
        for y in range(h):
            for x in (0, 1, w - 2, w - 1):
                buf[y * w + x] = 0
    elif kind == "camera":
        # Stock 43x32 camera: dark body -> flat fg, bright lens ring -> transparent cutout
        for y in range(h):
            for x in range(w):
                idx = stock_px[y * w + x]
                if idx == 0:
                    continue
                r, g, b = pal[idx]
                luma = 0.299 * r + 0.587 * g + 0.114 * b
                if luma < 120:
                    buf[y * w + x] = fg_idx
    elif kind == "play":
        # Stock 32x32 playback circle: dark circle -> flat fg, bright play triangle -> transparent cutout
        for y in range(h):
            for x in range(w):
                idx = stock_px[y * w + x]
                if idx == 0:
                    continue
                r, g, b = pal[idx]
                luma = 0.299 * r + 0.587 * g + 0.114 * b
                if luma < 120:
                    buf[y * w + x] = fg_idx
    elif kind == "wrench":
        # Stock 43x32 wrench + screwdriver: dark silhouette -> flat fg, bright handle detail -> cutout
        for y in range(h):
            for x in range(w):
                idx = stock_px[y * w + x]
                if idx == 0:
                    continue
                r, g, b = pal[idx]
                luma = 0.299 * r + 0.587 * g + 0.114 * b
                # Only keep solid dark tool silhouette (discard blue/gray anti-alias fringe > 75)
                if luma < 72:
                    buf[y * w + x] = fg_idx
    else:
        raise ValueError(kind)
    return bytes(buf)


def make_flat_pc_camera_icon(w: int, h: int, fg_idx: int, sub_idx: int, accent_idx: int) -> bytes:
    """Crisp flat modern desktop webcam icon (116x109) for Page 3 0x4803.
    Kept strictly inside y=10..98 so ly.sty's 160x93 box never clips it."""
    assert (w, h) == (116, 109)
    buf = bytearray(w * h)

    def fill_circle(cx, cy, r, col):
        r2 = r * r
        for y in range(max(0, int(cy - r - 1)), min(h, int(cy + r + 2))):
            for x in range(max(0, int(cx - r - 1)), min(w, int(cx + r + 2))):
                if (x - cx) ** 2 + (y - cy) ** 2 <= r2:
                    buf[y * w + x] = col

    def fill_round_rect(x0, y0, x1, y1, rad, col):
        for y in range(max(0, y0), min(h, y1)):
            for x in range(max(0, x0), min(w, x1)):
                cx = max(x0 + rad, min(x1 - 1 - rad, x))
                cy = max(y0 + rad, min(y1 - 1 - rad, y))
                if (x - cx) ** 2 + (y - cy) ** 2 <= rad * rad:
                    buf[y * w + x] = col

    cx, cy = 58.0, 44.5
    # Neck & desk stand base (drawn first so head overlaps cleanly)
    fill_round_rect(47, 73, 69, 87, 0, sub_idx)
    fill_round_rect(25, 85, 91, 96, 5, fg_idx)
    # Subtle notch cutout at bottom center of stand
    fill_round_rect(44, 93, 72, 96, 1, 0)

    # Webcam circular housing (y = 12..77)
    fill_circle(cx, cy, 32.5, fg_idx)
    # Recessed dark lens barrel
    fill_circle(cx, cy, 22.0, 0)
    # Outer slate lens ring
    fill_circle(cx, cy, 17.5, sub_idx)
    # Inner dark separator ring
    fill_circle(cx, cy, 13.0, 0)
    # Cobalt blue flat lens glass core
    fill_circle(cx, cy, 10.5, accent_idx)
    # Crisp flat highlight dot on lens
    fill_circle(cx - 4.0, cy - 4.0, 3.0, fg_idx)
    # Tiny top status indicator LED on housing bezel
    fill_circle(cx, 17.0, 2.3, accent_idx)
    return bytes(buf)


def make_flat_microsd_icon(w: int, h: int, fg_idx: int, sub_idx: int, accent_idx: int) -> bytes:
    """Crisp flat microSD card icon (116x54) for Page 3 0x4804 (100% visible in 160x60 box)."""
    assert (w, h) == (116, 54)
    buf = bytearray(w * h)

    def fill_rect(x0, y0, x1, y1, col):
        for y in range(max(0, y0), min(h, y1)):
            for x in range(max(0, x0), min(w, x1)):
                buf[y * w + x] = col

    def fill_round_rect(x0, y0, x1, y1, rad, col):
        for y in range(max(0, y0), min(h, y1)):
            for x in range(max(0, x0), min(w, x1)):
                cx = max(x0 + rad, min(x1 - 1 - rad, x))
                cy = max(y0 + rad, min(y1 - 1 - rad, y))
                if (x - cx) ** 2 + (y - cy) ** 2 <= rad * rad:
                    buf[y * w + x] = col

    # Authentic horizontal microSD silhouette (76x50, centered at x=20..96, y=2..52):
    # Left grip end (x=20..64, full height y=2..52) + stepped narrower tip (x=64..96, y=10..52)
    fill_round_rect(20, 2, 68, 52, 4, fg_idx)
    fill_round_rect(58, 10, 96, 52, 4, fg_idx)
    # Clean 45-degree diagonal bevel connecting full height (x=62, y=2) -> step (x=70, y=10)
    for y in range(2, 11):
        max_x = 62 + (y - 2)
        for x in range(60, 72):
            if x > max_x:
                buf[y * w + x] = 0
            else:
                buf[y * w + x] = fg_idx
    # Iconic microSD retention notch cutout on top edge of step (x=71..76, y=10..13)
    fill_rect(71, 10, 77, 13, 0)

    # Raised grip ridge on the left end (subtle slate vertical lip + separator gap)
    fill_round_rect(20, 2, 31, 52, 4, sub_idx)
    fill_rect(27, 2, 31, 52, sub_idx)
    fill_rect(31, 6, 34, 48, 0)

    # Sleek cobalt blue accent band on the card face
    fill_rect(38, 8, 60, 14, accent_idx)

    # 4 crisp flat contact/label bars on the right half (clean minimal microSD detail)
    for i in range(4):
        by = 17 + i * 8
        fill_round_rect(76, by, 90, by + 5, 1, sub_idx)

    # Crisp geometric "SD" badge on the main face (x=39..68, y=23..44)
    # Letter 'S' with rounded outer corners so it reads unmistakably as 'S' (not '5')
    fill_rect(41, 23, 50, 26, 0)   # top bar
    fill_rect(41, 32, 49, 35, 0)   # mid bar
    fill_rect(40, 41, 49, 44, 0)   # bot bar
    fill_rect(39, 25, 42, 33, 0)   # upper-left stem
    fill_rect(48, 34, 51, 42, 0)   # lower-right stem
    fill_rect(48, 25, 51, 27, 0)   # upper-right hook
    fill_rect(39, 40, 42, 42, 0)   # lower-left hook
    # Letter 'D' (x=55..68, y=23..44)
    fill_rect(55, 23, 58, 44, 0)   # left stem
    fill_rect(55, 23, 65, 26, 0)   # top
    fill_rect(55, 41, 65, 44, 0)   # bot
    fill_rect(65, 26, 68, 41, 0)   # right curve
    fill_rect(64, 24, 67, 27, 0)   # top-right shoulder
    fill_rect(64, 40, 67, 43, 0)   # bot-right shoulder
    return bytes(buf)


# ---------------------------------------------------------------- Theme application
def build_flat_menu_res(stock_menu: bytes, colors: dict[str, tuple[int, int, int]]) -> tuple[bytes, dict]:
    """Apply flat UI styling to all 5 UI pages (0..4) of menu.res."""
    out = bytearray(stock_menu)
    stats = {}

    # 1. Allocate/map palette indices on each page WITHOUT clobbering any icon colors.
    # Remember ly.sty fixed background/border indices:
    #   Page 0: body=5, accent_imgs=68, modal_bg=2 (unused by imgs), plate_box=1 (also gps icon)
    #   Page 1: body=1, accent_imgs=61, modal_bg=3 (unused by imgs)
    #   Page 2: body=2, accent_imgs=63, modal_bg=7 (unused by imgs)
    #   Page 3: usb_bg=1 (unused by imgs), accent_imgs=126
    #   Page 4: body=1, accent_imgs=114, modal_bg=6 (unused), dt_box=2 (unused), dt_border=3 (unused)

    page_specs = {
        0: dict(
            body_idx=5, accent_idx=68, modal_idx=2, extra_pal=[(1, colors["border"])],
            bar_id=0x483A, tab_box_id=0x480B, popup_id=0x4836,
            arrows=[(0x481F, "down"), (0x482B, "left"), (0x4830, "right"), (0x4833, "up")],
            tab_icons=[(0x482F, "clapper"), (0x4831, "wrench")],
            reserved={1, 2, 3, 4, 5, 68},
        ),
        1: dict(
            body_idx=1, accent_idx=61, modal_idx=3, extra_pal=[],
            bar_id=0x4848, tab_box_id=0x480B, popup_id=0x4845,
            arrows=[(0x482A, "down"), (0x4832, "left"), (0x483A, "right"), (0x483F, "up")],
            tab_icons=[(0x4834, "camera"), (0x483B, "wrench")],
            reserved={1, 2, 3, 4, 61},
        ),
        2: dict(
            body_idx=2, accent_idx=63, modal_idx=7, extra_pal=[(3, colors["usb_btn"])],
            bar_id=0x4831, tab_box_id=0x480E, popup_id=0x482E,
            arrows=[(0x481D, "down"), (0x481E, "left"), (0x482A, "right"), (0x482C, "up")],
            tab_icons=[(0x4821, "play"), (0x482B, "wrench")],
            reserved={1, 2, 3, 4, 6, 7, 8, 63},
        ),
        4: dict(
            body_idx=1, accent_idx=114, modal_idx=6,
            extra_pal=[(2, colors["accent"]), (3, colors["border"])],
            bar_id=0x480D, tab_box_id=0x4801, popup_id=0x480A,
            arrows=[(0x4802, "down"), (0x4803, "left"), (0x4807, "right"), (0x4809, "up")],
            tab_icons=[(0x4804, "camera"), (0x4805, "play"), (0x4806, "clapper"), (0x4808, "wrench")],
            reserved={1, 2, 3, 4, 6, 7, 114},
        ),
    }

    # --- Pages 0, 1, 2, 4 (Settings & Mode Menus) ---
    for pid, spec in page_specs.items():
        unused = find_unused_indices(bytes(out), pid, spec["reserved"])
        assert len(unused) >= 3, f"page {pid} needs 3 unused palette slots, found {len(unused)}"
        bar_idx, border_idx, fg_idx = unused[0], unused[1], unused[2]

        # Update palette colors
        set_palette_color(out, pid, spec["body_idx"], colors["bg"])
        set_palette_color(out, pid, spec["accent_idx"], colors["accent"])
        set_palette_color(out, pid, spec["modal_idx"], colors["dialog_bg"])
        for eidx, ergb in spec["extra_pal"]:
            set_palette_color(out, pid, eidx, ergb)
        set_palette_color(out, pid, bar_idx, colors["bar"])
        set_palette_color(out, pid, border_idx, colors["border"])
        set_palette_color(out, pid, fg_idx, colors["icon_fg"])

        # Snapshot stock palette for thresholding tab icons
        stock_pal, _ = M.find_image(stock_menu, pid, spec["bar_id"])
        m_bytes = bytes(out)

        # 1) Flatten 1057x58 top/bottom header & footer bar
        _, im_bar = M.find_image(m_bytes, pid, spec["bar_id"])
        m_bytes = replace_image_verified(m_bytes, pid, spec["bar_id"],
                                         make_solid(im_bar["w"], im_bar["h"], bar_idx))

        # 2) Clean flat 44x35 active tab highlight box (eliminates dark anti-aliased corner pixels)
        _, im_tab = M.find_image(m_bytes, pid, spec["tab_box_id"])
        m_bytes = replace_image_verified(m_bytes, pid, spec["tab_box_id"],
                                         make_solid(im_tab["w"], im_tab["h"], spec["accent_idx"]))

        # 3) Crisp 2px flat 212x125 popup/submenu border
        _, im_pop = M.find_image(m_bytes, pid, spec["popup_id"])
        m_bytes = replace_image_verified(m_bytes, pid, spec["popup_id"],
                                         make_flat_border_box(im_pop["w"], im_pop["h"], border_idx, 2))

        # 4) Crisp flat < ^ v > navigation chevrons
        for aid, adir in spec["arrows"]:
            _, im_a = M.find_image(m_bytes, pid, aid)
            m_bytes = replace_image_verified(m_bytes, pid, aid,
                                             make_flat_chevron(im_a["w"], im_a["h"], adir, fg_idx))

        # 5) Crisp flat white top-bar tab icons
        for tid, tkind in spec["tab_icons"]:
            _, im_t = M.find_image(stock_menu, pid, tid)
            stock_px = M.qlz3_decompress(stock_menu[im_t["off"]:im_t["off"] + im_t["size"]])
            flat_px = flatten_tab_icon(stock_px, stock_pal, im_t["w"], im_t["h"], fg_idx, tkind)
            m_bytes = replace_image_verified(m_bytes, pid, tid, flat_px)

        out = bytearray(m_bytes)
        stats[pid] = dict(bar_idx=bar_idx, border_idx=border_idx, fg_idx=fg_idx)

    # --- Page 3 (USB Mode Select & Mass Storage / PC Camera Screens) ---
    p3_unused = find_unused_indices(bytes(out), 3, {1, 2, 3, 126})
    p3_btn_idx, p3_fg_idx, p3_sub_idx = p3_unused[0], p3_unused[1], p3_unused[2]

    set_palette_color(out, 3, 1, colors["usb_bg"])
    set_palette_color(out, 3, 126, colors["accent"])
    set_palette_color(out, 3, p3_btn_idx, colors["usb_btn"])
    set_palette_color(out, 3, p3_fg_idx, colors["icon_fg"])
    set_palette_color(out, 3, p3_sub_idx, colors["icon_sub"])

    m_bytes = bytes(out)
    # 0x4801 (432x54): Unselected USB mode button (replaces gray gradient)
    _, im_u = M.find_image(m_bytes, 3, 0x4801)
    m_bytes = replace_image_verified(m_bytes, 3, 0x4801, make_solid(im_u["w"], im_u["h"], p3_btn_idx))

    # 0x4802 (432x54): Selected USB mode button (flat accent, clean corners)
    _, im_s = M.find_image(m_bytes, 3, 0x4802)
    m_bytes = replace_image_verified(m_bytes, 3, 0x4802, make_solid(im_s["w"], im_s["h"], 126))

    # 0x4803 (116x109): Flat desktop webcam icon
    _, im_cam = M.find_image(m_bytes, 3, 0x4803)
    m_bytes = replace_image_verified(
        m_bytes, 3, 0x4803,
        make_flat_pc_camera_icon(im_cam["w"], im_cam["h"], p3_fg_idx, p3_sub_idx, 126),
    )

    # 0x4804 (116x54): Flat microSD card icon
    _, im_usb = M.find_image(m_bytes, 3, 0x4804)
    m_bytes = replace_image_verified(
        m_bytes, 3, 0x4804,
        make_flat_microsd_icon(im_usb["w"], im_usb["h"], p3_fg_idx, p3_sub_idx, 126),
    )

    # Final verification: EVERY SINGLE image across ALL pages decodes identically under chunked copy!
    total_imgs = 0
    for pid, _, imgs in M.pages(m_bytes):
        for im in imgs:
            blob = m_bytes[im["off"]:im["off"] + im["size"]]
            a = M.qlz3_decompress(blob)
            b = qlz3_decompress_fast_chunked(blob)
            assert a == b and len(a) == im["w"] * im["h"], f"verify failed p{pid} {im['id']:#x}"
            total_imgs += 1
    stats["total_verified_images"] = total_imgs
    return m_bytes, stats


# ---------------------------------------------------------------- Preview renderer (zero deps)
def write_png_rgba(path: str, w: int, h: int, rgba: bytes) -> None:
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = bytearray()
    stride = w * 4
    for y in range(h):
        raw.append(0)
        raw.extend(rgba[y * stride:(y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))


def decode_str_res_glyph(str_res: bytes, lang_idx: int, str_id: int) -> tuple[int, int, list[list[int]]]:
    """Decode one string bitmap from str.res (lang_idx=2 for English, str_id 1-based)."""
    rec_idx = lang_idx * 215 + (str_id - 1)
    rec_off = 0x1C + rec_idx * 20
    _, _, _, _, w, h, sz, off = struct.unpack_from("<HHHHHHII", str_res, rec_off)
    blob = str_res[off:off + sz]
    dec = bytearray()
    i = 0
    while i < len(blob):
        b = blob[i]
        if b > 0xC0:
            dec.extend([blob[i + 1]] * (b & 0x3F))
            i += 2
        else:
            dec.append(b)
            i += 1
    pages_h = (h + 7) // 8
    grid = [[0] * w for _ in range(h)]
    for p in range(pages_h):
        for x in range(w):
            byte = dec[p * w + x] if p * w + x < len(dec) else 0
            for bit in range(8):
                y = p * 8 + bit
                if y < h and (byte & (1 << bit)):
                    grid[y][x] = 1
    return w, h, grid


class Canvas:
    def __init__(self, w: int, h: int, bg=(16, 18, 22)):
        self.w, self.h = w, h
        self.buf = bytearray(w * h * 4)
        self.fill_rect(0, 0, w, h, bg)

    def fill_rect(self, x0, y0, w, h, rgb):
        r, g, b = rgb
        px = bytes((r, g, b, 255))
        x1, y1 = min(self.w, x0 + w), min(self.h, y0 + h)
        x0, y0 = max(0, x0), max(0, y0)
        if x0 >= x1 or y0 >= y1:
            return
        row = px * (x1 - x0)
        for y in range(y0, y1):
            o = (y * self.w + x0) * 4
            self.buf[o:o + len(row)] = row

    def blit_menu_img_centered(self, m: bytes, page: int, iid: int, bx: int, by: int, bw: int, bh: int):
        """Replicate JieLi UI engine: center bitmap 1:1 inside (bx, by, bw, bh) and clip."""
        pal, im = M.find_image(m, page, iid)
        px = M.qlz3_decompress(m[im["off"]:im["off"] + im["size"]])
        iw, ih = im["w"], im["h"]
        ox = bx + (bw - iw) // 2
        oy = by + (bh - ih) // 2
        for y in range(max(by, oy), min(by + bh, oy + ih)):
            if not (0 <= y < self.h):
                continue
            sy = y - oy
            for x in range(max(bx, ox), min(bx + bw, ox + iw)):
                if not (0 <= x < self.w):
                    continue
                sx = x - ox
                p = px[sy * iw + sx]
                if p != 0:
                    r, g, b = pal[p]
                    o = (y * self.w + x) * 4
                    self.buf[o:o + 4] = bytes((r, g, b, 255))

    def blit_str_centered(self, str_res: bytes, str_id: int, bx: int, by: int, bw: int, bh: int,
                          rgb=(255, 255, 255), left_pad=None):
        sw, sh, grid = decode_str_res_glyph(str_res, 2, str_id)
        ox = (bx + left_pad) if left_pad is not None else (bx + (bw - sw) // 2)
        oy = by + (bh - sh) // 2
        r, g, b = rgb
        for y in range(sh):
            dy = oy + y
            if not (by <= dy < by + bh and 0 <= dy < self.h):
                continue
            for x in range(sw):
                if grid[y][x]:
                    dx = ox + x
                    if bx <= dx < bx + bw and 0 <= dx < self.w:
                        o = (dy * self.w + dx) * 4
                        self.buf[o:o + 4] = bytes((r, g, b, 255))

    def paste_canvas(self, other: "Canvas", dx: int, dy: int):
        for y in range(other.h):
            if 0 <= dy + y < self.h:
                so = y * other.w * 4
                do = ((dy + y) * self.w + dx) * 4
                self.buf[do:do + other.w * 4] = other.buf[so:so + other.w * 4]


def render_usb_mode_menu(m: bytes, str_res: bytes) -> Canvas:
    pal3, _ = M.find_image(m, 3, 0x4801)
    c = Canvas(432, 240, pal3[1])
    # Exact ly.sty Page 3 container: (104, 57, 244, 133)
    cx, cy, cw, ch = 104, 57, 244, 133
    buttons = [
        (0x03D2, 0x4802, 0x51),  # Mass Storage (selected)
        (0x0F91, 0x4801, 0x52),  # PC Camera (unselected)
        (0x1B51, 0x4801, 0x66),  # Dashcam Mode (unselected)
    ]
    for y_pct, iid, sid in buttons:
        by = cy + round(ch * y_pct / 10000)
        bh = round(ch * 0x0758 / 10000)
        c.blit_menu_img_centered(m, 3, iid, cx, by, cw, bh)
        c.blit_str_centered(str_res, sid, cx, by, cw, bh)
    return c


def render_settings_menu(m: bytes, str_res: bytes, with_popup: bool = False) -> Canvas:
    pal0, _ = M.find_image(m, 0, 0x483A)
    c = Canvas(432, 240, pal0[5])
    # Top bar & bottom bar (exact ly.sty Page 0 rects)
    c.blit_menu_img_centered(m, 0, 0x483A, 1, 1, 429, 35)
    c.blit_menu_img_centered(m, 0, 0x483A, 1, 205, 430, 34)
    # Active tab box + clapperboard + wrench
    c.blit_menu_img_centered(m, 0, 0x480B, 1, 1, 52, 36)
    c.blit_menu_img_centered(m, 0, 0x482F, 5, 2, 44, 34)
    c.blit_menu_img_centered(m, 0, 0x4831, 51, 2, 44, 34)
    # Menu rows (4 visible rows, row 0 selected; 1-based str.res IDs for English)
    rows = [
        (0x4845, 0x01, True),   # Video Resolution (selected)
        (0x483C, 0x02, False),  # Loop Recording
        (0x4843, 0x0D, False),  # High Dynamic Range
        (0x483E, 0x0F, False),  # Exposure
    ]
    for i, (icon_id, sid, sel) in enumerate(rows):
        ry = 36 + i * 42
        if sel:
            c.blit_menu_img_centered(m, 0, 0x4839, 0, ry, 432, 41)
        c.blit_menu_img_centered(m, 0, icon_id, 6, ry + 4, 34, 34)
        c.blit_str_centered(str_res, sid, 42, ry, 380, 41, left_pad=2)
    # Bottom bar chevrons (< ^ v >)
    c.blit_menu_img_centered(m, 0, 0x482B, 144, 206, 28, 32)
    c.blit_menu_img_centered(m, 0, 0x4833, 182, 206, 34, 32)
    c.blit_menu_img_centered(m, 0, 0x481F, 222, 206, 34, 32)
    c.blit_menu_img_centered(m, 0, 0x4830, 266, 206, 28, 32)
    if with_popup:
        # Submenu popup box (exact ly.sty Page 0 rect: 122, 38, 214, 128)
        px, py, pw, ph = 122, 38, 214, 128
        c.fill_rect(px, py, pw, ph, pal0[5])
        c.blit_menu_img_centered(m, 0, 0x4839, px + 4, py + 12, pw - 8, 34)
        c.blit_str_centered(str_res, 0x03, px + 4, py + 12, pw - 8, 34)
        c.blit_str_centered(str_res, 0x04, px + 4, py + 48, pw - 8, 34)
        c.blit_str_centered(str_res, 0x05, px + 4, py + 84, pw - 8, 34)
        c.blit_menu_img_centered(m, 0, 0x4836, px, py, pw, ph)
    return c


def render_usb_icons_screen(m: bytes) -> Canvas:
    pal3, _ = M.find_image(m, 3, 0x4801)
    c = Canvas(432, 240, pal3[1])
    # Exact ly.sty Page 3 box heights: Mass Storage = 160x60, PC Camera = 160x93
    c.blit_menu_img_centered(m, 3, 0x4804, 28, 90, 160, 60)
    c.blit_menu_img_centered(m, 3, 0x4803, 244, 73, 160, 93)
    return c


def render_comparison_sheet(stock_menu: bytes, flat_menu: bytes, str_res: bytes, out_path: str) -> None:
    """4-row x 2-column (Before | After) pixel-accurate screen comparison sheet."""
    pairs = [
        (render_usb_mode_menu(stock_menu, str_res), render_usb_mode_menu(flat_menu, str_res)),
        (render_settings_menu(stock_menu, str_res, False), render_settings_menu(flat_menu, str_res, False)),
        (render_settings_menu(stock_menu, str_res, True), render_settings_menu(flat_menu, str_res, True)),
        (render_usb_icons_screen(stock_menu), render_usb_icons_screen(flat_menu)),
    ]
    pad = 14
    sw = 2 * 432 + 3 * pad
    sh = len(pairs) * 240 + (len(pairs) + 1) * pad
    sheet = Canvas(sw, sh, (12, 13, 16))
    for r, (before, after) in enumerate(pairs):
        y = pad + r * (240 + pad)
        sheet.paste_canvas(before, pad, y)
        sheet.paste_canvas(after, pad * 2 + 432, y)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    write_png_rgba(out_path, sw, sh, bytes(sheet.buf))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-flash", required=True,
                    help="base 2 MiB flash image")
    ap.add_argument("--unpacked-dir", default="work/unpacked")
    ap.add_argument("--out-menu-res", default="work/mod/final/menu_flat.res")
    ap.add_argument("--out-flash", default="work/mod/final/flash_flat_ui.bin")
    ap.add_argument("--preview", default="work/mod/final/flat_ui_preview.png")
    # Customizable flat theme hex colors
    ap.add_argument("--bg", default="#262A33", help="settings menu body background")
    ap.add_argument("--bar", default="#1A1D24", help="settings top header & bottom footer bar")
    ap.add_argument("--accent", default="#2563EB", help="selected row, selected USB button & active tab")
    ap.add_argument("--border", default="#3B82F6", help="popup/submenu & dialog borders")
    ap.add_argument("--usb-bg", default="#161920", help="USB mode select background")
    ap.add_argument("--usb-btn", default="#323846", help="USB mode select unselected button")
    ap.add_argument("--dialog-bg", default="#1E222B", help="modal/confirm dialog background")
    ap.add_argument("--icon-fg", default="#E8ECF2", help="flat white for chevrons, tab & USB icons")
    ap.add_argument("--icon-sub", default="#94A3B8", help="secondary flat shade for USB icons")
    a = ap.parse_args()

    colors = {
        "bg": parse_hex_rgb(a.bg),
        "bar": parse_hex_rgb(a.bar),
        "accent": parse_hex_rgb(a.accent),
        "border": parse_hex_rgb(a.border),
        "usb_bg": parse_hex_rgb(a.usb_bg),
        "usb_btn": parse_hex_rgb(a.usb_btn),
        "dialog_bg": parse_hex_rgb(a.dialog_bg),
        "icon_fg": parse_hex_rgb(a.icon_fg),
        "icon_sub": parse_hex_rgb(a.icon_sub),
    }

    base = open(a.base_flash, "rb").read()
    assert len(base) == 0x200000
    _, members = M.res_members(base, a.unpacked_dir)
    # Always start from stock unpacked menu.res so re-runs are deterministic and never stack
    stock_menu = open(os.path.join(a.unpacked_dir, "res_res", "menu.res"), "rb").read()
    str_res = members["str.res"]

    flat_menu, stats = build_flat_menu_res(stock_menu, colors)
    print(f"flat menu.res built: {len(flat_menu)} B (all {stats['total_verified_images']} images chunked-decode verified)")

    if a.out_menu_res:
        os.makedirs(os.path.dirname(os.path.abspath(a.out_menu_res)), exist_ok=True)
        open(a.out_menu_res, "wb").write(flat_menu)
        print(f"wrote {a.out_menu_res}")

    if a.preview:
        render_comparison_sheet(stock_menu, flat_menu, str_res, a.preview)
        print(f"wrote preview {a.preview}")

    if a.out_flash:
        img = M.bake(base, a.unpacked_dir, {"menu.res": flat_menu})
        os.makedirs(os.path.dirname(os.path.abspath(a.out_flash)), exist_ok=True)
        open(a.out_flash, "wb").write(img)
        print(f"wrote {a.out_flash}  sha256 {hashlib.sha256(img).hexdigest()[:16]}")


if __name__ == "__main__":
    main()
