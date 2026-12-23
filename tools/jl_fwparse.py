#!/usr/bin/env python3
"""
Parse a JieLi SYDFS/SDFILE flash image (as dumped by jl_flash_backup.py) and extract its files.

Format notes: kagaimiq/jielie datafmt/sdfile.md, datafmt/br17-fw.md, periph/enc.md.
  - First 128 bytes: four 32-byte blocks, each scrambled independently with the ENC LFSR, key 0xFFFF
    (block 0 = flash header, blocks 1..3 = up to three file entries), then 'pdc:'/'pdn:' tags.
  - CRCs are CRC16/XMODEM (poly 0x1021, init 0).

Usage: python3 -I jl_fwparse.py IMAGE [--extract DIR]
"""
import argparse
import os
import struct
import sys

FILE_TYPES = {0: "undefined", 1: "uboot.boot (bootloader)", 2: "user.app (application)",
              3: "zone / extra file list", 4: "sdram.apu (compressed app)", 5: "ver.bin (version)",
              6: "sys.cfg (system config)", 7: "spc.aer (special area)", 8: "chip_key.bin"}


def crc16_xmodem(data, crc=0):
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def enc_crypt(data, key=0xFFFF):
    out = bytearray(data)
    for i in range(len(out)):
        out[i] ^= key & 0xFF
        key = ((key << 1) ^ (0x1021 if key & 0x8000 else 0)) & 0xFFFF
    return bytes(out)


def hexdump(b, base=0, n=64):
    for i in range(0, min(len(b), n), 16):
        c = b[i:i + 16]
        print(f"    {base + i:08x}: {' '.join(f'{x:02x}' for x in c):<47}  "
              + "".join(chr(x) if 32 <= x < 127 else "." for x in c))


def parse_header(blk):
    hdr_crc, list_crc, info1, info2, count, v1, v2 = struct.unpack_from("<HHIIIII", blk, 0)
    chiptype = blk[24:32]
    return dict(hdr_crc=hdr_crc, list_crc=list_crc, info1=info1, info2=info2, count=count,
                version1=v1, version2=v2, chiptype=chiptype)


def parse_entry(blk):
    ftype, resvd, dcrc, off, size, idx = struct.unpack_from("<BBHIII", blk, 0)
    name = blk[16:32].split(b"\0")[0].decode("latin-1")
    return dict(type=ftype, resvd=resvd, data_crc=dcrc, offset=off, size=size, index=idx, name=name)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--extract", metavar="DIR")
    a = ap.parse_args()
    img = open(a.image, "rb").read()
    print(f"# {a.image}: {len(img)} bytes")

    blocks = [enc_crypt(img[i:i + 32]) for i in range(0, 128, 32)]
    hdr = parse_header(blocks[0])
    calc_hdr = crc16_xmodem(blocks[0][2:32])
    print("\n## Flash header (decrypted, key 0xFFFF)")
    hexdump(blocks[0])
    print(f"  hdr_crc  0x{hdr['hdr_crc']:04x}  (calc over bytes 2..31: 0x{calc_hdr:04x} "
          f"{'OK' if calc_hdr == hdr['hdr_crc'] else 'MISMATCH'})")
    print(f"  list_crc 0x{hdr['list_crc']:04x}")
    print(f"  info1 (image size) 0x{hdr['info1']:x} ({hdr['info1']} bytes)   info2 0x{hdr['info2']:08x}")
    print(f"  file count {hdr['count']}   version1 0x{hdr['version1']:08x}   version2 0x{hdr['version2']:08x}")
    print(f"  chiptype {hdr['chiptype'].hex(' ')}")

    # file-list CRC candidates: over encrypted entries as stored, or decrypted
    n = max(0, min(hdr["count"], 3))
    stored = img[32:32 + 32 * n]
    dec = b"".join(blocks[1:1 + n])
    print(f"  list_crc candidates: stored={crc16_xmodem(stored):04x} decrypted={crc16_xmodem(dec):04x}")

    print("\n## pdc/pdn tags @0x80")
    hexdump(img[0x80:0xA0], 0x80, 32)

    entries = [parse_entry(b) for b in blocks[1:1 + n]]
    all_entries = list(entries)
    print("\n## Top-level file entries")
    for e in entries:
        show_entry(img, e)

    # nested file lists (type 3)
    for e in entries:
        if e["type"] == 3 and e["size"] % 32 == 0 and e["offset"] + e["size"] <= len(img):
            raw = img[e["offset"]:e["offset"] + e["size"]]
            print(f"\n## Nested list '{e['name']}' @0x{e['offset']:x} (raw first 64 bytes)")
            hexdump(raw, e["offset"])
            for variant, data in (("plain", raw), ("enc-per-32B", b"".join(enc_crypt(raw[i:i + 32]) for i in range(0, len(raw), 32)))):
                ents = [parse_entry(data[i:i + 32]) for i in range(0, len(data), 32)]
                ents = [x for x in ents if 0 < x["type"] < 16 and x["name"] and x["offset"] + x["size"] <= len(img)]
                if ents:
                    print(f"  parsed as {variant}: {len(ents)} entries")
                    for x in ents:
                        show_entry(img, x)
                        all_entries.append(x)
                    break

    if a.extract:
        os.makedirs(a.extract, exist_ok=True)
        seen = set()
        for e in all_entries:
            key = (e["name"], e["offset"])
            if key in seen or e["offset"] + e["size"] > len(img):
                continue
            seen.add(key)
            fn = os.path.join(a.extract, f"{e['offset']:06x}_{e['name'] or 'unnamed'}")
            with open(fn, "wb") as f:
                f.write(img[e["offset"]:e["offset"] + e["size"]])
        print(f"\nextracted {len(seen)} files to {a.extract}")


def show_entry(img, e):
    data = img[e["offset"]:e["offset"] + e["size"]]
    c = crc16_xmodem(data)
    print(f"  type {e['type']} ({FILE_TYPES.get(e['type'], '?')}), name '{e['name']}', idx {e['index']}, "
          f"off 0x{e['offset']:06x}, size 0x{e['size']:x} ({e['size']}), crc 0x{e['data_crc']:04x} "
          f"(calc 0x{c:04x} {'OK' if c == e['data_crc'] else '-'})")
    hexdump(data, e["offset"], 32)


if __name__ == "__main__":
    sys.exit(main())
