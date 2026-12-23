#!/usr/bin/env python3
"""
Build str.res + flash image + settings-menu mock for several candidate menu fonts.

  python3 tools/menu_font_gallery.py            # -> work/mod/fonts/<slug>/..., work/mod/fonts/gallery.png

Mocks paste the re-rendered strings over the stock live settings screenshot
(work/boot_assets/live_settings_menu_osd.png), aligned the way the firmware draws them
(bitmap left edge at the stock bitmap's left edge).
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_menu_font as mf    # noqa: E402
import jl_str_res as sr      # noqa: E402
from en_strings import EN_STRINGS  # noqa: E402

KENNEY = os.path.expanduser("~/Downloads/fonts/kenney_kenney-fonts/Fonts")
STOCK = "work/unpacked/res_res/str.res"
BASE_FLASH = "dumps/flash_20261212-203121_856015.bin"
SHOT = "work/boot_assets/live_settings_menu_osd.png"
OUT = "work/mod/fonts"
W, H = 432, 240

# slug: (label, ttf or None for raylib, normal size, 16px-cell size)
# Sizes are grid-exact for each pixel font (Pixel: x16, the others: x8).
VARIANTS = {
    "raylib":           ("raylib default (2x)",        None, None, None),
    "kenney_pixel":     ("Kenney Pixel 32pt",           "Kenney Pixel.ttf", 32, 16),
    "kenney_pixel_sq":  ("Kenney Pixel Square 16pt",    "Kenney Pixel Square.ttf", 16, 8),
    "kenney_mini":      ("Kenney Mini 24pt",            "Kenney Mini.ttf", 24, 16),
    "kenney_mini_sq":   ("Kenney Mini Square 24pt",     "Kenney Mini Square.ttf", 24, 16),
    "kenney_mini_mono": ("Kenney Mini Square Mono 24pt", "Kenney Mini Square Mono.ttf", 24, 16),
}

# menu rows in the screenshot: (string index, y range of the row)
MOCK_ROWS = [(430, (30, 72)), (431, (72, 114)), (535, (114, 156)), (444, (156, 198))]


def read_rgb(path):
    return bytearray(subprocess.run(["magick", path, "-depth", "8", "rgb:-"],
                                    capture_output=True, check=True).stdout)


def mock(stock: bytes, new: bytes, out_png: str):
    rgb = read_rgb(SHOT)
    rs, rn = sr.parse(stock), sr.parse(new)

    def px(x, y):
        i = (y * W + x) * 3
        return tuple(rgb[i:i + 3])

    def put(x, y, c):
        i = (y * W + x) * 3
        rgb[i:i + 3] = bytes(c)

    for k, (y0, y1) in MOCK_ROWS:
        pts = [(x, y) for y in range(y0, y1) for x in range(40, 430) if px(x, y) == (255, 255, 255)]
        bo = sr.bitmap(stock, rs[k])
        oy = min(y for y, r in enumerate(bo) if any(r))
        ox = min(x for x in range(rs[k]["w"]) if any(r[x] for r in bo))
        X0 = min(p[0] for p in pts) - ox          # bitmap origin on screen
        Y0 = min(p[1] for p in pts) - oy
        bg = px(425, (y0 + y1) // 2)
        for x, y in pts:
            put(x, y, bg)
        for y, r in enumerate(sr.bitmap(new, rn[k])):
            for x, v in enumerate(r):
                if v and 0 <= X0 + x < W and 0 <= Y0 + y < H:
                    put(X0 + x, Y0 + y, (255, 255, 255))
    subprocess.run(["magick", "-size", f"{W}x{H}", "-depth", "8", "rgb:-", "-scale", "200%", out_png],
                   input=bytes(rgb), check=True)


def main():
    stock = open(STOCK, "rb").read()
    tiles = [("stock", SHOT)]
    for slug, (label, ttf, size, small) in VARIANTS.items():
        d = os.path.join(OUT, slug)
        os.makedirs(d, exist_ok=True)
        cell = mf.render_cell_raylib if ttf is None else mf.ttf_renderer(os.path.join(KENNEY, ttf), size, small)
        new, _ = mf.build(stock, EN_STRINGS, cell)
        mf.verify(new, stock, EN_STRINGS)
        open(os.path.join(d, "str.res"), "wb").write(new)
        idxs = [k for k, t in sorted(EN_STRINGS.items()) if t is not None]
        mf.write_sheet(os.path.join(d, "strings.png"), stock, new, idxs, label)
        mock(stock, new, os.path.join(d, "menu_mock.png"))
        subprocess.run([sys.executable, "tools/jl_res_patch.py", "--base-flash", BASE_FLASH,
                        "--replace", f"str.res={d}/str.res", "--out", f"{d}/flash.bin"],
                       check=True, capture_output=True)
        print(f"{slug:18s} str.res {len(new):7d} B  -> {d}/")
        tiles.append((label, os.path.join(d, "menu_mock.png")))

    # gallery: 2 columns of labelled 2x mocks
    rows = []
    for i in range(0, len(tiles), 2):
        rows.append(os.path.join(OUT, f"_row{i}.png"))
    for i, rp in enumerate(rows):
        pair = tiles[i * 2:i * 2 + 2]
        c = ["magick", "-background", "#202020", "-fill", "#ffd54a", "-pointsize", "22"]
        for label, png in pair:
            c += ["(", png, "-resize", "864x480!", "-gravity", "north", "-background", "#202020",
                  "-splice", "0x34", "-annotate", "+0+4", label, "-bordercolor", "#202020", "-border", "8", ")"]
        subprocess.run(c + ["+append", rp], check=True)
    subprocess.run(["magick"] + rows + ["-background", "#202020", "-append", os.path.join(OUT, "gallery.png")],
                   check=True)
    for rp in rows:
        os.remove(rp)
    print(f"gallery -> {OUT}/gallery.png")


if __name__ == "__main__":
    main()
