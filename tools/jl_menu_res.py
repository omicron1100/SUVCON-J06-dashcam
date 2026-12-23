#!/usr/bin/env python3
"""
Inspect and edit UI bitmaps in res.res/menu.res (SUVCON / JieLi DV17).

menu.res layout (RU21):
  +0x08 u32 page count; +0x10 {u32 page_id, u32 page_off} per page.
  page + 0x0c: u32 image table offset, u16 image count
  page + 0x18: u32 palette colors (256), u32 palette offset, u32 palette bytes (BGRA x 256)
  image record (20 B): {u16 hdr_crc, u16 data_crc, u16 0, u16 id, u16 w, u16 h, u32 size, u32 off}
    hdr_crc = crc16_xmodem(rec[2:20]), data_crc = crc16_xmodem(blob); offsets are absolute in menu.res.
  blob = QuickLZ 1.5 level-3 stream (flags 0x4f long header / 0x4d short header) of w*h 8-bit
         palette indices, row-major. Index 0 is the OSD transparent key.

Page 4 is the USB app (mode-select menu) palette; its image 0x480d (1057x58) is the gray
gradient behind the mode-select items.

  python3 tools/jl_menu_res.py list
  python3 tools/jl_menu_res.py export --out-dir work/mod/menu_png          # needs Pillow
  python3 tools/jl_menu_res.py fill --page 4 --image 0x480d --index 193 \\
      --base-flash work/mod/final/flash.bin \\
      --out-flash  work/mod/final/flash_flat_mode_buttons.bin
"""
import argparse
import hashlib
import json
import os
import struct
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_repack              # noqa: E402
import jl_res_patch           # noqa: E402
import jl_unpack              # noqa: E402
from jl_unpack import crc16_xmodem  # noqa: E402

SECTOR = 0x1000


# ---------------------------------------------------------------- QuickLZ level 3
def qlz3_decompress(src: bytes) -> bytes:
    flags = src[0]
    assert flags & 1 and (flags >> 2) & 3 == 3, f"not a QuickLZ L3 stream (flags {flags:#x})"
    if flags & 2:
        clen, dlen = struct.unpack_from("<II", src, 1)
        s = 9
    else:
        clen, dlen = src[1], src[2]
        s = 3
    dst = bytearray()
    last = dlen - 1
    cw = 1

    def f4(i):
        return int.from_bytes(src[i:i + 4].ljust(4, b"\0"), "little")

    while True:
        if cw == 1:
            cw = f4(s) | (1 << 31)
            s += 4
        fetch = f4(s)
        if cw & 1:
            cw >>= 1
            if fetch & 3 == 0:
                off, ml, s = (fetch & 0xFF) >> 2, 3, s + 1
            elif fetch & 2 == 0:
                off, ml, s = (fetch & 0xFFFF) >> 2, 3, s + 2
            elif fetch & 1 == 0:
                off, ml, s = (fetch & 0xFFFF) >> 6, ((fetch >> 2) & 15) + 3, s + 2
            elif fetch & 127 != 3:
                off, ml, s = (fetch >> 7) & 0x1FFFF, ((fetch >> 2) & 0x1F) + 2, s + 3
            else:
                off, ml, s = fetch >> 15, ((fetch >> 7) & 255) + 3, s + 4
            p = len(dst) - off
            for k in range(ml):
                dst.append(dst[p + k])
        elif len(dst) < last - 10:
            dst.append(src[s])
            s += 1
            cw >>= 1
        else:
            while len(dst) <= last:
                if cw == 1:
                    s += 4
                    cw = 1 << 31
                dst.append(src[s])
                s += 1
                cw >>= 1
            assert s == clen, f"stream length {s} != header {clen}"
            return bytes(dst)


def qlz3_compress(data: bytes) -> bytes:
    """Simple QuickLZ L3 encoder: greedy longest match via a 3-byte hash chain, emitted as
    4-byte match tokens. Stays inside what the stock encoder produces (match offset >= 3,
    length <= 255): the camera's decoder copies matches in chunks, so overlapping offset-1/2
    matches decode wrong on the device even though qlz3_decompress accepts them."""
    n = len(data)
    assert n > 12
    body = bytearray()
    cw_pos, cw_bits, cw_val = None, 31, 0

    def token(is_match, payload):
        nonlocal cw_pos, cw_bits, cw_val
        if cw_bits == 31:
            if cw_pos is not None:
                struct.pack_into("<I", body, cw_pos, cw_val | (1 << 31))
            cw_pos, cw_bits, cw_val = len(body), 0, 0
            body.extend(b"\0\0\0\0")
        if is_match:
            cw_val |= 1 << cw_bits
        cw_bits += 1
        body.extend(payload)

    tail_start = n - 11  # decoder copies everything from here on as literals
    chains = {}
    i = 0
    while i < tail_start:
        best_len, best_off = 0, 0
        if i + 3 <= n:
            key = data[i:i + 3]
            for j in reversed(chains.get(key, [])[-64:]):
                off = i - j
                if off > 0x1FFFF:
                    break
                if off < 3:
                    continue
                limit = min(255, tail_start - i)
                L = 0
                while L < limit and data[j + L] == data[i + L]:
                    L += 1
                if L > best_len:
                    best_len, best_off = L, off
                    if L == limit:
                        break
        if best_len >= 3:
            v = 3 | ((best_len - 3) << 7) | (best_off << 15)
            token(True, struct.pack("<I", v))
            step = best_len
        else:
            token(False, data[i:i + 1])
            step = 1
        for k in range(i, min(i + step, n - 2)):
            chains.setdefault(data[k:k + 3], []).append(k)
        i += step
    # tail: literal bits; decoder skips a 4-byte word whenever the control word runs out
    for k in range(i, n):
        token(False, data[k:k + 1])
    struct.pack_into("<I", body, cw_pos, cw_val | (1 << 31))
    out = bytearray(b"\x4f") + struct.pack("<II", 9 + len(body), n) + body
    return bytes(out)


# ---------------------------------------------------------------- menu.res
def pages(m: bytes):
    for p in range(struct.unpack_from("<I", m, 8)[0]):
        pid, poff = struct.unpack_from("<II", m, 16 + p * 8)
        t, k = struct.unpack_from("<IH", m, poff + 0x0C)
        _, loff, llen = struct.unpack_from("<III", m, poff + 0x18)
        pal = [tuple(m[loff + i * 4:loff + i * 4 + 3][::-1]) for i in range(llen // 4)]
        imgs = []
        for j in range(k):
            rec = t + j * 20
            _, _, _, iid, w, h, sz, off = struct.unpack_from("<HHHHHHII", m, rec)
            imgs.append(dict(rec=rec, id=iid, w=w, h=h, size=sz, off=off))
        yield pid, pal, imgs


def find_image(m: bytes, page: int, iid: int):
    for pid, pal, imgs in pages(m):
        if pid == page:
            for im in imgs:
                if im["id"] == iid:
                    return pal, im
    raise SystemExit(f"image {iid:#x} not found on page {page}")


def replace_image(m: bytes, page: int, iid: int, pixels: bytes) -> bytes:
    """Re-encode an image in place (new blob must fit in the old one's space)."""
    _, im = find_image(m, page, iid)
    assert len(pixels) == im["w"] * im["h"]
    blob = qlz3_compress(pixels)
    assert qlz3_decompress(blob) == pixels
    assert len(blob) <= im["size"], f"new blob {len(blob)} B > stock slot {im['size']} B"
    out = bytearray(m)
    out[im["off"]:im["off"] + im["size"]] = blob + b"\0" * (im["size"] - len(blob))
    rec = im["rec"]
    struct.pack_into("<I", out, rec + 12, len(blob))
    struct.pack_into("<H", out, rec + 2, crc16_xmodem(blob))
    struct.pack_into("<H", out, rec, crc16_xmodem(bytes(out[rec + 2:rec + 20])))
    return bytes(out)


# ---------------------------------------------------------------- res.res in flash
def res_members(flash: bytes, unpacked_dir: str):
    manifest = json.load(open(os.path.join(unpacked_dir, "manifest.json")))
    fres = next(f for f in manifest["files"] if f["name"] == "res.res")
    off, size = fres["offset"], fres["size"]
    cur = jl_unpack.unpack_respack(flash[off:off + size])
    assert cur["header_crc_ok"] and cur["list_crc_ok"], "base res.res header/list CRC invalid"
    for e in cur["entries"]:
        assert e["data_crc_ok"], f"base res.res entry {e['name']} CRC invalid"
    return fres, {e["name"]: e["data"] for e in cur["entries"]}


def bake(base: bytes, unpacked_dir: str, replacements: dict, extra_files: dict | None = None) -> bytes:
    fres, members = res_members(base, unpacked_dir)
    off, size, nxt_crc = fres["offset"], fres["size"], fres["data_crc"]
    nxt = min(f["offset"] for f in json.load(open(os.path.join(unpacked_dir, "manifest.json")))["files"]
              if f["offset"] > off)
    members.update(replacements)
    files_meta = list(fres["respack"]["files"])
    if extra_files:
        existing = {m["name"] for m in files_meta}
        next_idx = max(m["index"] for m in files_meta) + 1
        for name, data in extra_files.items():
            members[name] = data
            if name not in existing:
                files_meta.append({"index": next_idx, "type": 0, "name": name})
                next_idx += 1
    with tempfile.TemporaryDirectory() as td:
        for name, data in members.items():
            open(os.path.join(td, name), "wb").write(data)
        blob, _ = jl_repack.pack_respack(td, files_meta)
    blob = jl_res_patch.force_crc16(blob, size, nxt_crc)
    img = bytearray(base)
    img[off:off + size] = blob
    img = bytes(img)
    assert img[:off] == base[:off] and img[off + size:] == base[off + size:]
    changed = [s for s in range(0, len(img), SECTOR) if img[s:s + SECTOR] != base[s:s + SECTOR]]
    assert all(off <= s < nxt for s in changed), "changes outside res.res"
    jl_repack.verify_image(img)
    print(f"changed 4 KiB sectors: {len(changed)}" + (f" ({changed[0]:#x}..{changed[-1] + SECTOR:#x})" if changed else ""))
    return img


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["list", "export", "fill"])
    ap.add_argument("--menu-res", default="work/unpacked/res_res/menu.res",
                    help="menu.res to read (ignored when --base-flash is given)")
    ap.add_argument("--base-flash", help="read menu.res from this 2 MiB flash image")
    ap.add_argument("--unpacked-dir", default="work/unpacked")
    ap.add_argument("--out-dir", default="work/mod/menu_png")
    ap.add_argument("--page", type=int, default=4)
    ap.add_argument("--image", type=lambda s: int(s, 0), default=0x480D)
    ap.add_argument("--index", type=int, help="palette index to fill the image with")
    ap.add_argument("--out-menu-res", help="write the edited menu.res here")
    ap.add_argument("--out-flash", help="write a 2 MiB flash image with only res.res changed")
    a = ap.parse_args()

    if a.base_flash:
        base = open(a.base_flash, "rb").read()
        assert len(base) == 0x200000
        m = res_members(base, a.unpacked_dir)[1]["menu.res"]
    else:
        m = open(a.menu_res, "rb").read()

    if a.cmd == "list":
        for pid, pal, imgs in pages(m):
            for im in imgs:
                print(f"page {pid} id {im['id']:#06x} {im['w']:5d}x{im['h']:<4d} {im['size']:6d} B @ {im['off']:#x}")
        return

    if a.cmd == "export":
        from PIL import Image
        os.makedirs(a.out_dir, exist_ok=True)
        for pid, pal, imgs in pages(m):
            flat = [c for rgb in pal for c in rgb]
            for im in imgs:
                px = qlz3_decompress(m[im["off"]:im["off"] + im["size"]])
                img = Image.frombytes("P", (im["w"], im["h"]), px)
                img.putpalette(flat)
                img.convert("RGB").save(os.path.join(a.out_dir, f"p{pid}_{im['id']:04x}.png"))
        print(f"exported to {a.out_dir}")
        return

    # fill
    assert a.index is not None and 1 <= a.index <= 255, "--index 1..255 required (0 is transparent)"
    pal, im = find_image(m, a.page, a.image)
    new = replace_image(m, a.page, a.image, bytes([a.index]) * (im["w"] * im["h"]))
    print(f"page {a.page} image {a.image:#x} {im['w']}x{im['h']} -> flat index {a.index} "
          f"RGB{pal[a.index]}; blob {im['size']} B -> {struct.unpack_from('<I', new, im['rec'] + 12)[0]} B")
    if a.out_menu_res:
        open(a.out_menu_res, "wb").write(new)
        print(f"wrote {a.out_menu_res}")
    if a.out_flash:
        assert a.base_flash, "--out-flash needs --base-flash"
        img = bake(base, a.unpacked_dir, {"menu.res": new})
        os.makedirs(os.path.dirname(os.path.abspath(a.out_flash)), exist_ok=True)
        open(a.out_flash, "wb").write(img)
        print(f"wrote {a.out_flash}  sha256 {hashlib.sha256(img).hexdigest()[:16]}")


if __name__ == "__main__":
    main()
