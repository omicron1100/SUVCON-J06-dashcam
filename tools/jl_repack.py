#!/usr/bin/env python3
"""
Repack unpacked JieLi DV17 (AC57xx) firmware components back into a valid
2 MiB SPI NOR flash image (or individual .apu / .res components).

Verified against the stock SUVCON dash cam flash dump (N3J6-20240904):
  * Top-level SYDFS header @0x0000 + 32-byte entries, each 32-byte block ENC(0xFFFF).
    - header_crc = crc16_xmodem(hdr_dec[2:32])
    - list_crc   = crc16_xmodem(raw_entries_bytes)
  * sdram.apu:
    - 16-byte header {u32 field0, u32 load_addr, u32 unpacked_size, u32 0}, ENC(0xFFFF)
    - payload = single raw LZ4 block (compatible with uboot's LZ4_decompress_fast),
      ENC-scrambled with key 0xFFFF restarting every 32 KiB (0x8000)
    - SYDFS data_crc = crc16_xmodem(hdr_dec + payload_dec, init=0x0000)
  * res.res / audlogo.res:
    - Nested SYDFS container: header + 32-byte entries per-32B ENC(0xFFFF),
      file payloads plaintext, 32-byte aligned, starting at 0x400.
    - SYDFS data_crc (outer) = crc16_xmodem(raw_res_blob)

Usage:
  python3 jl_repack.py --base-flash DUMP.bin --unpacked-dir work/unpacked --out out.bin [--verify]
  python3 jl_repack.py --base-flash DUMP.bin --sdram work/sdram_mod.bin --out out.bin --verify
"""
import argparse
import ctypes
import ctypes.util
import json
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_unpack  # noqa: E402


def lz4_block_compress_py(src: bytes) -> bytes:
    """Pure-Python LZ4 block compressor (standard LZ4 block format, zero deps).
    Produces output directly compatible with uboot's LZ4_decompress_fast."""
    n = len(src)
    if n == 0:
        return b""
    out = bytearray()
    anchor = 0
    i = 0
    mflimit = n - 12
    matchlimit = n - 5
    ht = {}

    def emit_len(length: int):
        while length >= 255:
            out.append(255)
            length -= 255
        out.append(length)

    while i < mflimit:
        seq = src[i:i + 4]
        ref = ht.get(seq)
        ht[seq] = i
        if ref is None or (i - ref) > 0xFFFF or src[ref:ref + 4] != seq:
            i += 1
            continue

        # Found a >= 4-byte match; extend it as far as possible
        ml = 4
        while i + ml < matchlimit and src[ref + ml] == src[i + ml]:
            ml += 1

        ll = i - anchor
        tok_ll = min(ll, 15)
        tok_ml = min(ml - 4, 15)
        out.append((tok_ll << 4) | tok_ml)
        if ll >= 15:
            emit_len(ll - 15)
        out += src[anchor:i]
        off = i - ref
        out.append(off & 0xFF)
        out.append((off >> 8) & 0xFF)
        if ml - 4 >= 15:
            emit_len((ml - 4) - 15)

        i += ml
        anchor = i

    # Final sequence: literals only
    ll = n - anchor
    tok_ll = min(ll, 15)
    out.append(tok_ll << 4)
    if ll >= 15:
        emit_len(ll - 15)
    out += src[anchor:n]
    return bytes(out)


def lz4_block_compress(src: bytes) -> bytes:
    """Compress raw bytes into a single LZ4 block (uses liblz4 if loadable, else pure Python)."""
    out = None
    try:
        lib_name = ctypes.util.find_library("lz4") or "liblz4.so.1"
        lib = ctypes.CDLL(lib_name)
        lib.LZ4_compressBound.argtypes = [ctypes.c_int]
        lib.LZ4_compressBound.restype = ctypes.c_int
        lib.LZ4_compress_default.argtypes = [
            ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int
        ]
        lib.LZ4_compress_default.restype = ctypes.c_int
        bound = lib.LZ4_compressBound(len(src))
        dst = ctypes.create_string_buffer(bound)
        n = lib.LZ4_compress_default(src, dst, len(src), bound)
        if n > 0:
            out = dst.raw[:n]
    except OSError:
        pass
    if out is None:
        out = lz4_block_compress_py(src)
    # Self-verify with jl_unpack's pure-Python LZ4 decompressor
    check = jl_unpack.lz4_block_decompress(out, expect=len(src))
    if check != src:
        raise RuntimeError("LZ4 round-trip mismatch")
    return out


def pack_sdram_apu(app_bytes: bytes, orig_apu_hdr: dict) -> tuple[bytes, int]:
    """Pack sdram_04000000.bin -> (raw_sdram_apu_blob, sydfs_data_crc)."""
    f0 = int(orig_apu_hdr["field0"], 0)
    load = int(orig_apu_hdr["load"], 0)
    f3 = int(orig_apu_hdr["field3"], 0)
    hdr_dec = struct.pack("<IIII", f0, load, len(app_bytes), f3)
    payload_dec = lz4_block_compress(app_bytes)
    sydfs_crc = jl_unpack.crc16_xmodem(hdr_dec + payload_dec, 0)
    blob = jl_unpack.enc(hdr_dec) + jl_unpack.enc_chunked(payload_dec, 0x8000)
    return blob, sydfs_crc


def align_up(val: int, align: int) -> int:
    return (val + align - 1) & ~(align - 1)


def pack_respack(res_dir: str, orig_files_meta: list[dict]) -> tuple[bytes, int]:
    """Pack a directory of resource files into a nested SYDFS .res blob."""
    count = len(orig_files_meta)
    data_start = max(0x400, align_up(32 + 32 * count, 0x20))
    body = bytearray()
    entries_raw = bytearray()
    cur_off = data_start
    for meta in orig_files_meta:
        name = meta["name"]
        path = os.path.join(res_dir, name)
        data = open(path, "rb").read()
        dcrc = jl_unpack.crc16_xmodem(data)
        pad = cur_off - (data_start + len(body))
        if pad > 0:
            body += b"\xff" * pad
        name_b = name.encode("latin-1")[:16].ljust(16, b"\x00")
        ent = struct.pack("<BBHIII", meta["type"], 0, dcrc, cur_off, len(data), meta["index"]) + name_b
        entries_raw += jl_unpack.enc(ent)
        body += data
        cur_off = align_up(cur_off + len(data), 0x20)

    total_size = data_start + len(body)
    hdr_size = cur_off  # SYDFS header stores 32-byte-aligned end offset
    list_crc = jl_unpack.crc16_xmodem(entries_raw)
    hdr_body = struct.pack("<HIII", list_crc, hdr_size, 0, count) + b"\x00" * 16
    hdr_crc = jl_unpack.crc16_xmodem(hdr_body)
    hdr_raw = jl_unpack.enc(struct.pack("<H", hdr_crc) + hdr_body)

    out = bytearray(b"\xff" * total_size)
    out[0:32] = hdr_raw
    out[32:32 + len(entries_raw)] = entries_raw
    out[data_start:data_start + len(body)] = body
    blob = bytes(out)
    return blob, jl_unpack.crc16_xmodem(blob)


def build_flash_image(
    base_flash: bytes,
    manifest: dict,
    sdram_bin: bytes | None = None,
    res_dir: str | None = None,
    audlogo_dir: str | None = None,
) -> bytes:
    """Rebuild the full 2 MiB SPI NOR flash image, preserving uboot/ver/cmd_zone."""
    flash_len = len(base_flash)
    out = bytearray(b"\xff" * flash_len)

    # Preserve untouched tail / VM area if any data exists past image_size
    orig_img_end = manifest["image_size"]
    if orig_img_end < flash_len:
        out[orig_img_end:] = base_flash[orig_img_end:]

    new_entries = []
    cur_off = 0x1000  # uboot.boot starts at 0x1000

    for fmeta in manifest["files"]:
        name = fmeta["name"]
        orig_off = fmeta["offset"]
        orig_sz = fmeta["size"]

        if name in ("uboot.boot", "ver.bin", "cmd_zone"):
            # Keep fixed early-boot offsets byte-for-byte identical
            blob = base_flash[orig_off:orig_off + orig_sz]
            dcrc = fmeta["data_crc"]
            off = orig_off
            cur_off = max(cur_off, align_up(off + len(blob), 0x1000))
        elif name == "sdram.apu":
            off = max(orig_off, align_up(cur_off, 0x1000))
            if sdram_bin is not None:
                blob, dcrc = pack_sdram_apu(sdram_bin, fmeta["apu_header"])
            else:
                blob = base_flash[orig_off:orig_off + orig_sz]
                dcrc = fmeta["data_crc"]
            cur_off = align_up(off + len(blob), 0x1000)
        elif name == "res.res":
            off = align_up(cur_off, 0x1000)
            if res_dir is not None:
                blob, dcrc = pack_respack(res_dir, fmeta["respack"]["files"])
            else:
                blob = base_flash[orig_off:orig_off + orig_sz]
                dcrc = fmeta["data_crc"]
            cur_off = align_up(off + len(blob), 0x1000)
        elif name == "audlogo.res":
            off = align_up(cur_off, 0x1000)
            if audlogo_dir is not None:
                blob, dcrc = pack_respack(audlogo_dir, fmeta["respack"]["files"])
            else:
                blob = base_flash[orig_off:orig_off + orig_sz]
                dcrc = fmeta["data_crc"]
            cur_off = align_up(off + len(blob), 0x1000)
        elif name == "__zone2.zon":
            off = align_up(cur_off, 0x1000)
            blob = b""
            dcrc = 0
        else:
            off = align_up(cur_off, 0x1000)
            blob = base_flash[orig_off:orig_off + orig_sz]
            dcrc = fmeta["data_crc"]
            cur_off = align_up(off + len(blob), 0x1000)

        if off + len(blob) > flash_len:
            raise ValueError(f"{name} overflows flash ({off + len(blob):#x} > {flash_len:#x})")

        out[off:off + len(blob)] = blob
        new_entries.append(dict(
            type=fmeta["type"],
            data_crc=dcrc,
            offset=off,
            size=len(blob),
            index=fmeta["index"],
            name=name,
        ))

    image_size = new_entries[-1]["offset"] + new_entries[-1]["size"]

    # Build top-level SYDFS header + entries
    entries_raw = bytearray()
    for e in new_entries:
        name_b = e["name"].encode("latin-1")[:16].ljust(16, b"\x00")
        ent = struct.pack("<BBHIII", e["type"], 0, e["data_crc"], e["offset"], e["size"], e["index"]) + name_b
        entries_raw += jl_unpack.enc(ent)

    list_crc = jl_unpack.crc16_xmodem(entries_raw)
    hdr_body = struct.pack("<HIII", list_crc, image_size, 0, len(new_entries)) + b"\x00" * 16
    hdr_crc = jl_unpack.crc16_xmodem(hdr_body)
    hdr_raw = jl_unpack.enc(struct.pack("<H", hdr_crc) + hdr_body)

    # Copy untouched 0x100..0x1000 metadata (pdc:/pdn: tags etc.) from base flash
    out[0:0x1000] = base_flash[0:0x1000]
    out[0:32] = hdr_raw
    out[32:32 + len(entries_raw)] = entries_raw

    # Also update the backup SYDFS directory copy inside cmd_zone (+0x200)
    cmd_e = next((e for e in new_entries if e["name"] == "cmd_zone"), None)
    if cmd_e is not None:
        bak_off = cmd_e["offset"] + 0x200
        out[bak_off:bak_off + 32] = hdr_raw
        out[bak_off + 32:bak_off + 32 + len(entries_raw)] = entries_raw

    return bytes(out)


def verify_image(img: bytes, expected_sdram: bytes | None = None):
    """Run full unpack & CRC verification on a built flash image."""
    fs = jl_unpack.parse_sydfs(img)
    assert fs["header_crc_ok"], "Top-level SYDFS header CRC FAILED"
    hdr = jl_unpack.enc(img[:32])
    _, list_crc, _, _, count = struct.unpack_from("<HHIII", hdr)
    assert jl_unpack.crc16_xmodem(img[32:32 + 32 * count]) == list_crc, "Top-level SYDFS list CRC FAILED"

    for e in fs["entries"]:
        blob = img[e["offset"]:e["offset"] + e["size"]]
        if e["name"] == "uboot.boot":
            banks = jl_unpack.unpack_bankcb(blob)
            for b in banks:
                assert b["hdr_crc_ok"] and b["data_crc_ok"], f"uboot bank {b['bank']} CRC FAILED"
        elif e["name"] == "sdram.apu":
            h_dec = jl_unpack.enc(blob[:16])
            f0, load, unp, f3 = struct.unpack("<IIII", h_dec)
            p_dec = jl_unpack.enc_chunked(blob[16:], 0x8000)
            calc_crc = jl_unpack.crc16_xmodem(h_dec + p_dec, 0)
            assert calc_crc == e["data_crc"], f"sdram.apu SYDFS CRC mismatch: {calc_crc:#x} != {e['data_crc']:#x}"
            app = jl_unpack.lz4_block_decompress(p_dec, expect=unp)
            if expected_sdram is not None:
                assert app == expected_sdram, "sdram.apu round-trip byte mismatch!"
        elif e["name"].endswith(".res"):
            assert jl_unpack.crc16_xmodem(blob) == e["data_crc"], f"{e['name']} outer CRC FAILED"
            sub = jl_unpack.unpack_respack(blob)
            assert sub["header_crc_ok"] and sub["list_crc_ok"], f"{e['name']} inner header/list CRC FAILED"
            for s in sub["entries"]:
                assert s["data_crc_ok"], f"{e['name']}/{s['name']} data CRC FAILED"

    print(f"VERIFY OK: SYDFS header/list CRCs, uboot banks, sdram.apu LZ4+CRC, and all .res packs valid "
          f"(image_size={fs['image_size']:#x}, free={len(img) - fs['image_size']:,} bytes)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-flash", required=True, help="Original 2 MiB flash dump")
    ap.add_argument("--manifest", default=None, help="manifest.json from jl_unpack.py (default: <unpacked-dir>/manifest.json)")
    ap.add_argument("--unpacked-dir", default=None, help="Directory created by jl_unpack.py")
    ap.add_argument("--sdram", default=None, help="Override path to sdram_04000000.bin")
    ap.add_argument("--res-dir", default=None, help="Override path to res_res/ directory")
    ap.add_argument("--audlogo-dir", default=None, help="Override path to audlogo_res/ directory")
    ap.add_argument("--out", required=True, help="Output 2 MiB flash image path")
    ap.add_argument("--verify", action="store_true", help="Verify repacked image by unpacking and checking all CRCs")
    a = ap.parse_args()

    manifest_path = a.manifest or (os.path.join(a.unpacked_dir, "manifest.json") if a.unpacked_dir else None)
    if not manifest_path or not os.path.exists(manifest_path):
        ap.error("Provide --manifest or --unpacked-dir containing manifest.json")

    base_flash = open(a.base_flash, "rb").read()
    manifest = json.load(open(manifest_path))

    sdram_path = a.sdram or (os.path.join(a.unpacked_dir, "sdram_04000000.bin") if a.unpacked_dir else None)
    res_dir = a.res_dir or (os.path.join(a.unpacked_dir, "res_res") if a.unpacked_dir else None)
    audlogo_dir = a.audlogo_dir or (os.path.join(a.unpacked_dir, "audlogo_res") if a.unpacked_dir else None)

    sdram_bin = open(sdram_path, "rb").read() if sdram_path else None
    out_img = build_flash_image(base_flash, manifest, sdram_bin=sdram_bin, res_dir=res_dir, audlogo_dir=audlogo_dir)
    with open(a.out, "wb") as f:
        f.write(out_img)
    print(f"Wrote {len(out_img):,} bytes -> {a.out}")

    if a.verify:
        verify_image(out_img, expected_sdram=sdram_bin)


if __name__ == "__main__":
    main()
