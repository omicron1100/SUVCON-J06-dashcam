#!/usr/bin/env python3
"""
Build a custom 2 MiB SPI NOR flash image that patches ONLY the sdram.apu
partition (0x015000..0x08f000) while keeping Sector 0 (SYDFS directory),
uboot.boot, ver.bin, cmd_zone, res.res (including any flashed menu font),
audlogo.res, and the VM settings region 100% BYTE-FOR-BYTE UNTOUCHED.

How it keeps Sector 0 and cmd_zone untouched:
  1. Applies all verified static patches from jl_ram_patch.py to stock
     sdram_04000000.bin (817,416 bytes), verifying every expected stock byte.
  2. Compresses with liblz4 LZ4_compress_HC(level=12), which fits well under
     the stock LZ4 payload size (497,250 bytes).
  3. Expands a handful of LZ4 matches into literals so the valid LZ4 block
     length equals EXACTLY 497,250 bytes (matching uboot's strict
     LZ4_decompress_fast return-value check at 0x3f07566: r4 == sydfs.size - 16).
  4. Solves a 16-bit GF(2) linear system over alternate identical match offsets
     (off1 <-> off2 within the 64 KiB LZ4 window) so crc16_xmodem(hdr + payload)
     equals the exact stock SYDFS data_crc (0xf089) without altering a single
     decompressed byte or the compressed length.
  5. Triple-verifies via:
       - liblz4 C LZ4_decompress_fast (exact consumed bytes == 497,250 & exact output)
       - jl_unpack pure-Python LZ4 decompressor
       - jl_repack.verify_image() full SYDFS + uboot + sdram.apu + .res CRC check

Usage:
  python3 tools/jl_sdram_patch.py \
      --base-flash work/mod/final/flash.bin \
      --out work/mod/final/flash_custom_all.bin
"""
import argparse
import ctypes
import ctypes.util
import glob
import hashlib
import json
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_ram_patch as rp  # noqa: E402
import jl_repack           # noqa: E402
import jl_unpack           # noqa: E402

SECTOR = 0x1000
SDRAM_BASE = 0x04000000


def load_liblz4() -> ctypes.CDLL:
    candidates = []
    found = ctypes.util.find_library("lz4")
    if found:
        candidates.append(found)
    candidates += sorted(glob.glob("/nix/store/*-lz4-*-lib/lib/liblz4.so.1"))
    candidates += ["liblz4.so.1", "liblz4.so"]
    for path in candidates:
        try:
            lib = ctypes.CDLL(path)
            lib.LZ4_compressBound.argtypes = [ctypes.c_int]
            lib.LZ4_compressBound.restype = ctypes.c_int
            lib.LZ4_compress_HC.argtypes = [
                ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int
            ]
            lib.LZ4_compress_HC.restype = ctypes.c_int
            lib.LZ4_decompress_fast.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
            lib.LZ4_decompress_fast.restype = ctypes.c_int
            return lib
        except OSError:
            continue
    raise RuntimeError("Could not load liblz4.so.1 (needed for LZ4_compress_HC & LZ4_decompress_fast)")


def lz4_hc_compress(lib: ctypes.CDLL, src: bytes, level: int = 12) -> bytes:
    bound = lib.LZ4_compressBound(len(src))
    dst = ctypes.create_string_buffer(bound)
    n = lib.LZ4_compress_HC(src, dst, len(src), bound, level)
    if n <= 0:
        raise RuntimeError(f"LZ4_compress_HC failed: {n}")
    return dst.raw[:n]


def lz4_verify_fast(lib: ctypes.CDLL, comp: bytes, expect_out: bytes):
    """Verify using the exact C LZ4_decompress_fast algorithm inlined in uboot."""
    # Add 16B sentinel slack to catch any overrun if stream were malformed
    src_buf = ctypes.create_string_buffer(comp + b"\x00" * 16, len(comp) + 16)
    dst_buf = ctypes.create_string_buffer(len(expect_out))
    consumed = lib.LZ4_decompress_fast(src_buf, dst_buf, len(expect_out))
    if consumed != len(comp):
        raise RuntimeError(f"LZ4_decompress_fast consumed {consumed} != {len(comp)}")
    if dst_buf.raw != expect_out:
        raise RuntimeError("LZ4_decompress_fast output byte mismatch!")


def parse_lz4_sequences(comp: bytes, raw: bytes) -> list[dict]:
    """Parse a raw LZ4 block into a list of sequences:
       {'out_lit': int, 'lits': bytes, 'out_match': int, 'off': int|None, 'ml': int}"""
    seqs = []
    ip = 0
    op = 0
    n = len(comp)
    while ip < n:
        tok = comp[ip]
        ip += 1
        ll = tok >> 4
        if ll == 15:
            while True:
                b = comp[ip]
                ip += 1
                ll += b
                if b != 255:
                    break
        lits = comp[ip:ip + ll]
        ip += ll
        out_lit = op
        op += ll
        if ip >= n:
            seqs.append({"out_lit": out_lit, "lits": lits, "out_match": op, "off": None, "ml": 0})
            break
        off = comp[ip] | (comp[ip + 1] << 8)
        ip += 2
        ml = (tok & 0xF) + 4
        if (tok & 0xF) == 15:
            while True:
                b = comp[ip]
                ip += 1
                ml += b
                if b != 255:
                    break
        out_match = op
        op += ml
        seqs.append({"out_lit": out_lit, "lits": lits, "out_match": out_match, "off": off, "ml": ml})
    assert op == len(raw), f"parsed output len {op} != {len(raw)}"
    return seqs


def encode_lz4_sequences(seqs: list[dict]) -> bytes:
    """Encode parsed LZ4 sequences back to a standard LZ4 block, returning bytes."""
    out = bytearray()

    def emit_ext(v: int):
        while v >= 255:
            out.append(255)
            v -= 255
        out.append(v)

    for idx, s in enumerate(seqs):
        lits = s["lits"]
        ll = len(lits)
        tok_ll = min(ll, 15)
        if s["off"] is None:
            assert idx == len(seqs) - 1
            out.append(tok_ll << 4)
            if ll >= 15:
                emit_ext(ll - 15)
            out += lits
        else:
            ml = s["ml"]
            assert ml >= 4
            tok_ml = min(ml - 4, 15)
            out.append((tok_ll << 4) | tok_ml)
            if ll >= 15:
                emit_ext(ll - 15)
            out += lits
            off = s["off"]
            assert 1 <= off <= 65535
            out.append(off & 0xFF)
            out.append((off >> 8) & 0xFF)
            if ml - 4 >= 15:
                emit_ext((ml - 4) - 15)
    return bytes(out)


def ext_len_bytes(v: int) -> int:
    if v < 15:
        return 0
    return (v - 15) // 255 + 1


def seq_encoded_size(s: dict) -> int:
    ll = len(s["lits"])
    sz = 1 + ext_len_bytes(ll) + ll
    if s["off"] is not None:
        sz += 2 + ext_len_bytes(s["ml"] - 4)
    return sz


def grow_lz4_to_exact_size(seqs: list[dict], raw: bytes, target_size: int) -> list[dict]:
    """Grow an LZ4 sequence list to EXACTLY target_size bytes by converting selected
    matches (or 1-byte match tails) into literals while preserving exact decompressed output."""
    cur_size = sum(seq_encoded_size(s) for s in seqs)
    if cur_size > target_size:
        raise ValueError(f"LZ4 stream ({cur_size}B) already exceeds target_size ({target_size}B)!")
    if cur_size == target_size:
        return seqs

    # Work on a mutable list; keep last sequence untouched (LZ4 final literals safety)
    seqs = [dict(s) for s in seqs]
    need = target_size - cur_size

    # Pass 1: for larger deltas, merge a sequence with its successor by turning its match into literals.
    # For a match of length ml, turning it into literals saves 1 (next token) + 2 (offset) + ext(ml-4)
    # and costs ml + (ext(ll1+ml+ll2) - ext(ll1) - ext(ll2)).
    i = 0
    while need >= 3 and i < len(seqs) - 2:
        s = seqs[i]
        nxt = seqs[i + 1]
        if s["off"] is not None and 4 <= s["ml"] <= 14:
            # Merging s and nxt turns s's match into literals appended between s["lits"] and nxt["lits"]
            merged_lits = s["lits"] + raw[s["out_match"]:s["out_match"] + s["ml"]] + nxt["lits"]
            merged = {
                "out_lit": s["out_lit"],
                "lits": merged_lits,
                "out_match": nxt["out_match"],
                "off": nxt["off"],
                "ml": nxt["ml"],
            }
            delta = seq_encoded_size(merged) - (seq_encoded_size(s) + seq_encoded_size(nxt))
            if 1 <= delta <= need:
                seqs[i:i + 2] = [merged]
                need -= delta
                continue
        i += 1

    # Pass 2: fine-grained +1 byte adjustments by shortening a match with ml >= 5 by 1 byte
    # and prepending that 1 byte to the next sequence's literals!
    i = 0
    while need > 0 and i < len(seqs) - 1:
        s = seqs[i]
        nxt = seqs[i + 1]
        if s["off"] is not None and s["ml"] >= 5:
            old_sz = seq_encoded_size(s) + seq_encoded_size(nxt)
            new_s = dict(s, ml=s["ml"] - 1)
            moved_byte = raw[s["out_match"] + s["ml"] - 1 : s["out_match"] + s["ml"]]
            new_nxt = dict(nxt, out_lit=nxt["out_lit"] - 1, lits=moved_byte + nxt["lits"])
            new_sz = seq_encoded_size(new_s) + seq_encoded_size(new_nxt)
            delta = new_sz - old_sz
            if 1 <= delta <= need:
                seqs[i] = new_s
                seqs[i + 1] = new_nxt
                need -= delta
                continue
        i += 1

    if need != 0:
        raise RuntimeError(f"Could not adjust LZ4 block to exact target size (remaining delta={need})")
    return seqs


def force_lz4_crc16_via_alt_offsets(
    hdr_dec: bytes,
    seqs: list[dict],
    raw: bytes,
    target_crc: int,
) -> bytes:
    """Keep exact compressed length and exact decompressed bytes, while matching
    crc16_xmodem(hdr_dec + payload_dec, init=0) == target_crc by flipping selected
    match offsets to alternate identical matches within the 64 KiB LZ4 window."""
    # Encode baseline and record the exact byte offset of each sequence's 2-byte match offset field
    base_payload = bytearray()
    off_positions = []  # (seq_idx, payload_byte_pos)

    def emit_ext(v: int):
        while v >= 255:
            base_payload.append(255)
            v -= 255
        base_payload.append(v)

    for idx, s in enumerate(seqs):
        lits = s["lits"]
        ll = len(lits)
        tok_ll = min(ll, 15)
        if s["off"] is None:
            base_payload.append(tok_ll << 4)
            if ll >= 15:
                emit_ext(ll - 15)
            base_payload += lits
        else:
            ml = s["ml"]
            tok_ml = min(ml - 4, 15)
            base_payload.append((tok_ll << 4) | tok_ml)
            if ll >= 15:
                emit_ext(ll - 15)
            base_payload += lits
            off_positions.append((idx, len(base_payload)))
            base_payload.append(s["off"] & 0xFF)
            base_payload.append((s["off"] >> 8) & 0xFF)
            if ml - 4 >= 15:
                emit_ext((ml - 4) - 15)

    base_crc = jl_unpack.crc16_xmodem(hdr_dec + bytes(base_payload), 0)
    if base_crc == target_crc:
        return bytes(base_payload)

    # Find ~64 sequences that have an alternate identical match within the 64 KiB LZ4 window.
    # For each candidate, compute the exact 16-bit CRC XOR delta of switching off1 -> off2.
    # Remember: CRC16-XMODEM is strictly affine over GF(2), so flipping a subset S of independent
    # byte positions XORs their individual deltas into base_crc!
    need_xor = base_crc ^ target_crc
    candidates = []  # list of (payload_pos, alt_off, delta_crc16)

    # Precompute CRC16 linearity helper: delta of XORing 2 bytes at payload_pos is
    # crc16(zero_prefix + diff_2B + zero_suffix) — or simply compute directly in O(1) via precomputed
    # CRC shift? Wait: 64 full CRCs over 500 KB takes ~1s, OR we can compute CRC of ONLY the suffix
    # from payload_pos! Even faster: pick candidates near the END of the stream (last 80 KB)!
    # A candidate at payload_pos has suffix length <= 80 KB -> 64 candidates take < 0.05 seconds!
    full_len = len(hdr_dec) + len(base_payload)

    # Search from the end backwards (so CRC suffix is short and fast!)
    for idx, ppos in reversed(off_positions):
        s = seqs[idx]
        om = s["out_match"]
        ml = s["ml"]
        orig_off = s["off"]
        if ml > 16 or om < 1024:
            continue
        pat = raw[om : om + ml]
        win_start = max(0, om - 65535)
        # Search for another occurrence of pat in raw[win_start : om] != om - orig_off
        alt_off = None
        search_pos = win_start
        while True:
            hit = raw.find(pat, search_pos, om)
            if hit < 0:
                break
            cand_off = om - hit
            if cand_off != orig_off and 1 <= cand_off <= 65535:
                # Extra safety: verify non-overlapping OR valid overlapping LZ4 copy
                # (If hit + ml <= om, it's completely non-overlapping, 100% safe!)
                if hit + ml <= om:
                    alt_off = cand_off
                    break
            search_pos = hit + 1
        if alt_off is None:
            continue

        # Compute exact 16-bit XOR delta of changing those 2 bytes at ppos
        d0 = (orig_off & 0xFF) ^ (alt_off & 0xFF)
        d1 = ((orig_off >> 8) & 0xFF) ^ ((alt_off >> 8) & 0xFF)
        rem_zeros = len(base_payload) - (ppos + 2)
        delta = jl_unpack.crc16_xmodem(bytes([d0, d1]) + b"\x00" * rem_zeros, 0)
        if delta != 0:
            candidates.append((ppos, alt_off, delta))
        if len(candidates) >= 64:
            break

    # GF(2) Gaussian elimination over 16 bits to express need_xor as XOR of a subset of candidates
    basis = {}  # bit_pos -> (vec_val, mask_of_candidate_indices)
    for ci, (_, _, delta) in enumerate(candidates):
        v = delta
        m = 1 << ci
        for bit in sorted(basis.keys(), reverse=True):
            if (v >> bit) & 1:
                bv, bm = basis[bit]
                v ^= bv
                m ^= bm
        if v != 0:
            msb = v.bit_length() - 1
            basis[msb] = (v, m)
        if len(basis) == 16:
            break

    v = need_xor
    chosen_mask = 0
    for bit in sorted(basis.keys(), reverse=True):
        if (v >> bit) & 1:
            bv, bm = basis[bit]
            v ^= bv
            chosen_mask ^= bm

    if v != 0:
        raise RuntimeError(f"GF(2) CRC16 basis incomplete (rank={len(basis)}/16, rem={v:#06x})")

    patched = bytearray(base_payload)
    flipped = 0
    for ci, (ppos, alt_off, _) in enumerate(candidates):
        if (chosen_mask >> ci) & 1:
            patched[ppos] = alt_off & 0xFF
            patched[ppos + 1] = (alt_off >> 8) & 0xFF
            flipped += 1

    final_crc = jl_unpack.crc16_xmodem(hdr_dec + bytes(patched), 0)
    assert final_crc == target_crc, f"CRC solve mismatch: {final_crc:#06x} != {target_crc:#06x}"
    print(f"  LZ4 CRC16 exact match solved: flipped {flipped} alternate match offsets -> CRC 0x{final_crc:04x} (stock 0x{target_crc:04x})")
    return bytes(patched)


def apply_static_patches_to_sdram(
    stock_sdram: bytes,
    front_kbps: int,
    rear_kbps: int,
    audio_hz: int,
    unplug_ms: int,
    osd_yuv: int,
    osd_text: str | None,
    osd_font_path: str | None,
    ux_bridge: bool = True,
    sound_hz: int = 8000,
    usb_connect: str = "menu",
    menu_tap: bool = False,
    key_beep: str = "stock",
    mute_beep_rec: bool = False,
    uxmod_loader: bool = False,
) -> tuple[bytes, list[str]]:
    """Apply all verified static patches from jl_ram_patch onto stock sdram_04000000.bin."""
    patches = rp.build_patches(
        front_kbps=front_kbps,
        rear_kbps=rear_kbps,
        audio_hz=audio_hz,
        unplug_ms=unplug_ms,
        osd_yuv=osd_yuv,
        front_30fps=True,
        auto_msd=False,
        auto_uvc=False,
        guard_usb_rec=True,
        auto_rec=False,
        uvc_1080p=True,
        osd_text=osd_text,
        osd_font_path=osd_font_path,
        ux_bridge=ux_bridge,
        sound_hz=sound_hz,
        usb_connect_msd=(ux_bridge and usb_connect == "msd"),
        menu_tap=(ux_bridge and menu_tap),
        key_beep=key_beep,
        mute_beep_rec=mute_beep_rec,
        uxmod_loader=uxmod_loader,
    )
    buf = bytearray(stock_sdram)
    applied = []
    seen_ranges = []
    for name, addr, expected_stock, new_bytes in patches:
        off = addr - SDRAM_BASE
        if off < 0 or off + len(expected_stock) > len(buf):
            # Runtime BSS addresses (0x0442ADA4 / 0x0442D7D0): inherited from sensor table natively at cold boot
            print(f"  [skip BSS] 0x{addr:08x} ({name})")
            continue
        actual = bytes(buf[off : off + len(expected_stock)])
        if actual != expected_stock:
            raise AssertionError(
                f"Stock byte mismatch at 0x{addr:08x} ({name}): "
                f"actual={actual[:16].hex()} expected={expected_stock[:16].hex()}"
            )
        # Check for accidental overlaps between different patches
        r_start, r_end = off, off + len(new_bytes)
        for p_start, p_end, p_name in seen_ranges:
            if max(r_start, p_start) < min(r_end, p_end):
                raise AssertionError(f"Overlapping patches: {name} ({r_start:#x}..{r_end:#x}) vs {p_name}")
        seen_ranges.append((r_start, r_end, name))
        buf[r_start:r_end] = new_bytes
        if new_bytes != expected_stock:
            applied.append(f"0x{addr:08x} ({len(new_bytes):4d}B): {name}")
    return bytes(buf), applied


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--preset", choices=("basic", "full"), default="full",
                    help="'basic' = camera quality upgrade only (14 Mbps front 30 fps, 4.5 Mbps cabin, "
                         "32 kHz audio, 1080p@30 UVC webcam, 15 s shutdown delay; keeps stock OSD font/text/color, "
                         "stock 8 kHz chimes, and stock USB menu — works directly on a stock dump). "
                         "'full' (default) = includes white OSD + Kenney font + UX bridge + 32 kHz chimes.")
    ap.add_argument("--base-flash", required=True, help="Base 2 MiB flash image (e.g. dumps/flash_<ts>_856015.bin)")
    ap.add_argument("--unpacked-dir", default="work/unpacked", help="Directory with stock sdram_04000000.bin and manifest.json")
    ap.add_argument("--front-kbps", type=int, default=14000)
    ap.add_argument("--rear-kbps", type=int, default=4500)
    ap.add_argument("--audio-hz", type=int, default=32000)
    ap.add_argument("--unplug-ms", type=int, default=15000)
    ap.add_argument("--osd-yuv", type=lambda x: int(x, 0), default=None,
                    help="24-bit YUV OSD color (default: stock 0x00e20095 for basic, white 0x00eb8080 for full)")
    ap.add_argument("--osd-text", default=None,
                    help="Custom watermark template (max 31 ASCII chars), or 'none' for stock")
    ap.add_argument("--osd-font", default=None,
                    help="Path to 9088-byte 2bpp ASCII OSD font, or 'none' for stock")
    ap.add_argument("--sound-hz", type=int, default=None,
                    help="DAC rate for poweron/poweroff.adp (default: 8000 for basic, 32000 for full; "
                         "clips in audlogo.res must be encoded at the same rate)")
    ap.add_argument("--no-ux-bridge", dest="ux_bridge", action="store_false", default=None,
                    help="Keep stock USB Mass Storage / PC Camera behavior (no UX bridge)")
    ap.add_argument("--ux-bridge", dest="ux_bridge", action="store_true",
                    help="Enable UX bridge (live LCD preview, seamless USB mode switching)")
    ap.add_argument("--usb-connect", choices=("msd", "menu"), default=None,
                    help="What plugging into a USB host does (requires UX bridge): 'msd' = straight to Mass Storage, "
                         "'menu' = stock 3-choice mode menu.")
    ap.add_argument("--no-menu-tap", dest="menu_tap", action="store_false", default=None,
                    help="Don't make a MENU tap on the USB screens open the mode menu (hold OK still does)")
    ap.add_argument("--key-beep", choices=("stock", "click", "mute"), default="stock",
                    help="Key-press beep PCM at 0x04097660: stock (99ms loud tone), click (soft 18ms tick), or mute (silence)")
    ap.add_argument("--mute-beep-rec", action="store_true",
                    help="Install STUB7 @ 0x040218a0 to suppress button beeps whenever video recording is active")
    ap.add_argument("--uxmod-loader", action="store_true",
                    help="Install STUB8 @ 0x040218b8 to load mnt/spiflash/res/uxmod.bin into 0x05FF0000 at boot")
    ap.add_argument("--out", required=True, help="Output 2 MiB flash image")
    ap.add_argument("--out-sdram", default=None, help="Optional: also save patched 817,416B sdram binary")
    a = ap.parse_args()

    is_basic = (a.preset == "basic")
    osd_yuv = a.osd_yuv if a.osd_yuv is not None else (0x00E20095 if is_basic else 0x00EB8080)
    osd_text = a.osd_text if a.osd_text is not None else (None if is_basic else "yyyy-nn-dd hh:mm:ss")
    if isinstance(osd_text, str) and osd_text.lower() in ("", "none", "stock"):
        osd_text = None
    osd_font = a.osd_font if a.osd_font is not None else (None if is_basic else "assets/osd_kenney_mini_square_mono.bin")
    if isinstance(osd_font, str) and osd_font.lower() in ("", "none", "stock"):
        osd_font = None
    sound_hz = a.sound_hz if a.sound_hz is not None else (8000 if is_basic else 32000)
    ux_bridge = a.ux_bridge if a.ux_bridge is not None else (not is_basic)
    usb_connect = a.usb_connect if a.usb_connect is not None else ("menu" if (is_basic or not ux_bridge) else "msd")
    menu_tap = a.menu_tap if a.menu_tap is not None else (not is_basic and ux_bridge)

    base = open(a.base_flash, "rb").read()
    assert len(base) == 0x200000, f"base flash must be 2 MiB, got {len(base)}"
    manifest = json.load(open(os.path.join(a.unpacked_dir, "manifest.json")))
    fapu = next(f for f in manifest["files"] if f["name"] == "sdram.apu")
    nxt_off = min(f["offset"] for f in manifest["files"] if f["offset"] > fapu["offset"])
    apu_off, apu_size, apu_crc = fapu["offset"], fapu["size"], fapu["data_crc"]
    payload_target_size = apu_size - 16
    hdr_meta = fapu["apu_header"]

    stock_sdram = open(os.path.join(a.unpacked_dir, "sdram_04000000.bin"), "rb").read()
    assert len(stock_sdram) == hdr_meta["unpacked_size"]

    print(f"=== 1. Applying verified static patches to stock sdram_04000000.bin (preset={a.preset}) ===")
    patched_sdram, applied = apply_static_patches_to_sdram(
        stock_sdram,
        front_kbps=a.front_kbps,
        rear_kbps=a.rear_kbps,
        audio_hz=a.audio_hz,
        unplug_ms=a.unplug_ms,
        osd_yuv=osd_yuv,
        osd_text=osd_text,
        osd_font_path=osd_font,
        ux_bridge=ux_bridge,
        sound_hz=sound_hz,
        usb_connect=usb_connect,
        menu_tap=menu_tap,
        key_beep=a.key_beep,
        mute_beep_rec=a.mute_beep_rec,
        uxmod_loader=a.uxmod_loader,
    )
    print(f"Applied {len(applied)} static patches (817,416 B -> {len(patched_sdram):,} B):")
    for line in applied:
        print(f"  + {line}")
    if a.out_sdram:
        open(a.out_sdram, "wb").write(patched_sdram)

    print("\n=== 2. Compressing with LZ4-HC(12) & matching exact stock size + CRC16 ===")
    lib = load_liblz4()
    comp_hc = lz4_hc_compress(lib, patched_sdram, level=12)
    print(f"  LZ4-HC(12) payload size: {len(comp_hc):,} B (stock target: {payload_target_size:,} B, headroom: {payload_target_size - len(comp_hc):,} B)")
    if len(comp_hc) > payload_target_size:
        raise RuntimeError(f"Patched sdram LZ4-HC payload ({len(comp_hc)}B) exceeds stock size ({payload_target_size}B)!")

    seqs = parse_lz4_sequences(comp_hc, patched_sdram)
    seqs_exact = grow_lz4_to_exact_size(seqs, patched_sdram, payload_target_size)
    comp_exact = encode_lz4_sequences(seqs_exact)
    assert len(comp_exact) == payload_target_size
    lz4_verify_fast(lib, comp_exact, patched_sdram)
    print(f"  Exact-size LZ4 verified: {len(comp_exact):,} B -> {len(patched_sdram):,} B")

    hdr_dec = struct.pack(
        "<IIII",
        int(hdr_meta["field0"], 0),
        int(hdr_meta["load"], 0),
        len(patched_sdram),
        int(hdr_meta["field3"], 0),
    )
    comp_final = force_lz4_crc16_via_alt_offsets(hdr_dec, seqs_exact, patched_sdram, apu_crc)
    assert len(comp_final) == payload_target_size

    print("\n=== 3. Triple-verifying final sdram.apu against uboot exact checks ===")
    # Check 1: C liblz4 LZ4_decompress_fast (identical algorithm to uboot @ 0x3f07112..0x3f07566)
    lz4_verify_fast(lib, comp_final, patched_sdram)
    print("  [OK] liblz4 C LZ4_decompress_fast: consumed == 497,250 B, output == patched_sdram")
    # Check 2: Pure-Python LZ4 decompressor
    assert jl_unpack.lz4_block_decompress(comp_final, expect=len(patched_sdram)) == patched_sdram
    print("  [OK] jl_unpack pure-Python LZ4 decompressor matches byte-for-byte")
    # Check 3: ENC(0xFFFF) header + 32 KiB chunked payload + SYDFS CRC
    apu_blob = jl_unpack.enc(hdr_dec) + jl_unpack.enc_chunked(comp_final, 0x8000)
    assert len(apu_blob) == apu_size
    assert jl_unpack.crc16_xmodem(hdr_dec + comp_final, 0) == apu_crc
    print(f"  [OK] ENC(0xFFFF) + 32 KiB chunking + CRC16 (0x{apu_crc:04x}) verified")

    # Splice ONLY sdram.apu into base flash image!
    img = bytearray(base)
    img[apu_off : apu_off + apu_size] = apu_blob
    img = bytes(img)

    # Check 4: Every byte outside sdram.apu (0x015000..0x08f000) is 100% untouched!
    assert img[:apu_off] == base[:apu_off], "Bytes BEFORE sdram.apu changed!"
    assert img[apu_off + apu_size:] == base[apu_off + apu_size:], "Bytes AFTER sdram.apu changed!"
    changed = [s for s in range(0, len(img), SECTOR) if img[s:s + SECTOR] != base[s:s + SECTOR]]
    assert all(apu_off <= s < nxt_off for s in changed), "Changed sector outside sdram.apu window!"
    print(f"  [OK] Changed 4 KiB sectors: {len(changed)} ({changed[0]:#x}..{changed[-1] + SECTOR:#x}), ALL strictly inside sdram.apu")

    # Check 5: Full image SYDFS + uboot + sdram.apu + res.res + audlogo.res unpack verification!
    jl_repack.verify_image(img, expected_sdram=patched_sdram)

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    open(a.out, "wb").write(img)
    sha = hashlib.sha256(img).hexdigest()
    print(f"\nWrote {len(img):,} bytes -> {a.out}")
    print(f"SHA-256: {sha}")


if __name__ == "__main__":
    main()
