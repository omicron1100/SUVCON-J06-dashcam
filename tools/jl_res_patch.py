#!/usr/bin/env python3
"""
Build a flash image that changes ONLY the res.res region (0x8f000..0x109000).

The rebuilt res.res is padded to the stock size and its last two bytes are chosen so that
crc16_xmodem(res.res) equals the stock value.  Therefore the top-level SYDFS directory
(sector 0) and its backup copy in cmd_zone (+0x200) stay byte-identical: uboot.boot,
ver.bin, cmd_zone, sdram.apu and audlogo.res are untouched.

  python3 tools/jl_res_patch.py --base-flash dumps/flash_...bin \
      --replace str.res=work/mod/res_res/str.res --out work/mod/flash_menu_font.bin
"""
import argparse
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_repack   # noqa: E402
import jl_unpack   # noqa: E402

SECTOR = 0x1000


def _crc_table():
    t = []
    for i in range(256):
        c = i << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
        t.append(c)
    return t


_T = _crc_table()


def crc16_step(c: int, data: bytes) -> int:
    for b in data:
        c = ((c << 8) & 0xFFFF) ^ _T[((c >> 8) ^ b) & 0xFF]
    return c


def force_crc16(blob: bytes, size: int, target: int) -> bytes:
    """Pad blob with 0xFF to `size` and patch the last 2 bytes so crc16_xmodem == target."""
    if len(blob) == size and jl_unpack.crc16_xmodem(blob) == target:
        return blob                      # unchanged contents: nothing to fix
    if len(blob) + 2 > size:
        raise ValueError(f"rebuilt res.res ({len(blob)}B) leaves no room for CRC fix in {size}B")
    padded = bytearray(blob + b"\xff" * (size - len(blob)))
    pre = crc16_step(0, bytes(padded[:-2]))
    for v in range(0x10000):
        tail = bytes([v >> 8, v & 0xFF])
        if crc16_step(pre, tail) == target:
            padded[-2:] = tail
            assert jl_unpack.crc16_xmodem(bytes(padded)) == target
            return bytes(padded)
    raise RuntimeError("no CRC fix found")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-flash", required=True)
    ap.add_argument("--unpacked-dir", default="work/unpacked")
    ap.add_argument("--replace", action="append", default=[], metavar="NAME=PATH",
                    help="replace a res.res member, e.g. str.res=work/mod/res_res/str.res")
    ap.add_argument("--out", required=True, help="output 2 MiB flash image")
    a = ap.parse_args()

    base = open(a.base_flash, "rb").read()
    manifest = json.load(open(os.path.join(a.unpacked_dir, "manifest.json")))
    fres = next(f for f in manifest["files"] if f["name"] == "res.res")
    nxt = min(f["offset"] for f in manifest["files"] if f["offset"] > fres["offset"])
    off, size, crc = fres["offset"], fres["size"], fres["data_crc"]

    with tempfile.TemporaryDirectory() as td:
        shutil.copytree(os.path.join(a.unpacked_dir, "res_res"), td, dirs_exist_ok=True)
        stock_blob, _ = jl_repack.pack_respack(td, fres["respack"]["files"])
        assert stock_blob == base[off:off + len(stock_blob)], "stock res.res does not round-trip"
        for spec in a.replace:
            name, path = spec.split("=", 1)
            assert os.path.exists(os.path.join(td, name)), f"{name} not in res.res"
            shutil.copyfile(path, os.path.join(td, name))
        blob, _ = jl_repack.pack_respack(td, fres["respack"]["files"])

    print(f"res.res: stock {size}B, rebuilt {len(blob)}B, slot {nxt - off}B")
    blob = force_crc16(blob, size, crc)

    img = bytearray(base)
    img[off:off + size] = blob
    img = bytes(img)

    # Sanity: everything outside res.res is untouched and the image unpacks cleanly
    assert img[:off] == base[:off] and img[off + size:] == base[off + size:]
    changed = [s for s in range(0, len(img), SECTOR) if img[s:s + SECTOR] != base[s:s + SECTOR]]
    if changed:
        print(f"changed 4 KiB sectors: {len(changed)}  ({changed[0]:#x}..{changed[-1] + SECTOR:#x})")
    else:
        print("changed 4 KiB sectors: 0 (identical to base flash)")
    assert all(off <= s < nxt for s in changed)
    jl_repack.verify_image(img)

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    open(a.out, "wb").write(img)
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
