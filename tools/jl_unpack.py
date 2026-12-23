#!/usr/bin/env python3
"""
Unpack a JieLi DV17 (AC57xx) SPI flash image into its components.

Findings this is based on (SUVCON dash cam, flash dump 2026-12-12):
  * SYDFS header @0 + 32-byte file entries, each 32-byte block ENC-scrambled with key 0xFFFF.
  * uboot.boot   = BANKCB container; every 16-byte header and every data portion is ENC-scrambled
                   individually with key 0xFFFF; header/data CRCs are CRC16/XMODEM of the plaintext.
  * sdram.apu    = 16-byte header {u32 ?, u32 load_addr, u32 unpacked_size, u32 0} (ENC 0xFFFF),
                   then ONE LZ4 block whose ENC keystream (key 0xFFFF) restarts every 32 KiB.
  * ver.bin, cmd_zone = plaintext. res.res / audlogo.res = resource packs (header per-32B ENC).
  * ENC = JieLi LFSR stream cipher (CRC16-CCITT LFSR, see kagaimiq/jielie periph/enc.md).

Usage: python3 -I jl_unpack.py FLASH.bin OUTDIR
"""
import json
import os
import struct
import sys


def crc16_xmodem(data, crc=0):
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def enc(data, key=0xFFFF):
    out = bytearray(data)
    for i in range(len(out)):
        out[i] ^= key & 0xFF
        key = ((key << 1) ^ (0x1021 if key & 0x8000 else 0)) & 0xFFFF
    return bytes(out)


def enc_chunked(data, chunk, key=0xFFFF):
    return b"".join(enc(data[i:i + chunk], key) for i in range(0, len(data), chunk))


def lz4_block_decompress(src, expect=None):
    out, i = bytearray(), 0
    while i < len(src):
        tok = src[i]; i += 1
        ll = tok >> 4
        if ll == 15:
            while True:
                b = src[i]; i += 1; ll += b
                if b != 255:
                    break
        out += src[i:i + ll]; i += ll
        if i >= len(src):
            break                                   # last sequence = literals only
        off = src[i] | src[i + 1] << 8; i += 2
        ml = (tok & 15) + 4
        if (tok & 15) == 15:
            while True:
                b = src[i]; i += 1; ml += b
                if b != 255:
                    break
        if off == 0 or off > len(out):
            raise ValueError(f"bad LZ4 offset {off} at input {i}, output {len(out)}")
        for _ in range(ml):                         # byte-wise: overlapping copies are legal
            out.append(out[-off])
    if expect is not None and len(out) != expect:
        raise ValueError(f"LZ4 output {len(out)} != expected {expect}")
    return bytes(out)


def parse_sydfs(img):
    hdr = enc(img[0:32])
    hdr_crc, list_crc, info1, info2, count = struct.unpack_from("<HHIII", hdr)
    ok = crc16_xmodem(hdr[2:32]) == hdr_crc
    entries = []
    for i in range(count):
        e = enc(img[32 + 32 * i: 64 + 32 * i])
        ftype, _, dcrc, off, size, idx = struct.unpack_from("<BBHIII", e)
        entries.append(dict(type=ftype, data_crc=dcrc, offset=off, size=size, index=idx,
                            name=e[16:32].split(b"\0")[0].decode("latin-1")))
    return dict(header_crc_ok=ok, image_size=info1, count=count, entries=entries)


def unpack_respack(blob):
    """res.res / audlogo.res: a nested SYDFS whose header+entries are per-32B ENC, data plaintext."""
    h = enc(blob[:32])
    hcrc, lcrc, size, _, count = struct.unpack_from("<HHIII", h)
    out = {"header_crc_ok": crc16_xmodem(h[2:32]) == hcrc,
           "list_crc_ok": crc16_xmodem(blob[32:32 + 32 * count]) == lcrc, "entries": []}
    for i in range(count):
        e = enc(blob[32 + 32 * i:64 + 32 * i])
        ftype, _, dcrc, off, sz, idx = struct.unpack_from("<BBHIII", e)
        data = blob[off:off + sz]
        out["entries"].append(dict(index=idx, type=ftype, offset=off, size=sz, data_crc=dcrc,
                                   data_crc_ok=crc16_xmodem(data) == dcrc,
                                   name=e[16:32].split(b"\0")[0].decode("latin-1"), data=data))
    return out


def unpack_bankcb(blob):
    h = enc(blob[0:16])
    cnt, size, load, off, dcrc, hcrc = struct.unpack("<HHIIHH", h)
    banks = [dict(bank="master", size=size, load=load, offset=off, data_crc=dcrc,
                  hdr_crc_ok=crc16_xmodem(h[:14]) == hcrc)]
    for i in range(1, cnt):
        hb = enc(blob[16 * i:16 * i + 16])
        num, sz, ld, of, dc, hc = struct.unpack("<HHIIHH", hb)
        banks.append(dict(bank=num, size=sz, load=ld, offset=of, data_crc=dc,
                          hdr_crc_ok=crc16_xmodem(hb[:14]) == hc))
    for b in banks:
        data = enc(blob[b["offset"]:b["offset"] + b["size"]])
        b["data_crc_ok"] = crc16_xmodem(data) == b["data_crc"]
        b["data"] = data
    return banks


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        return 1
    img = open(sys.argv[1], "rb").read()
    outdir = sys.argv[2]
    os.makedirs(outdir, exist_ok=True)
    fs = parse_sydfs(img)
    manifest = {"source": os.path.basename(sys.argv[1]), "header_crc_ok": fs["header_crc_ok"],
                "image_size": fs["image_size"], "files": []}
    print(f"SYDFS: header CRC {'OK' if fs['header_crc_ok'] else 'BAD'}, image size 0x{fs['image_size']:x}, "
          f"{fs['count']} files")
    for e in fs["entries"]:
        blob = img[e["offset"]:e["offset"] + e["size"]]
        rec = {k: v for k, v in e.items()}
        with open(os.path.join(outdir, f"raw_{e['name']}"), "wb") as f:
            f.write(blob)
        if e["name"] == "uboot.boot":
            banks = unpack_bankcb(blob)
            rec["banks"] = []
            for b in banks:
                fn = f"uboot_{b['bank']}_{b['load']:08x}.bin"
                with open(os.path.join(outdir, fn), "wb") as f:
                    f.write(b["data"])
                rec["banks"].append({k: (hex(v) if k in ("load",) else v) for k, v in b.items() if k != "data"} | {"file": fn})
                print(f"  uboot.boot bank {b['bank']}: load 0x{b['load']:08x} size {b['size']} "
                      f"hdrCRC {'OK' if b['hdr_crc_ok'] else 'BAD'} dataCRC {'OK' if b['data_crc_ok'] else 'BAD'} -> {fn}")
        elif e["name"] == "sdram.apu":
            h = enc(blob[:16])
            f0, load, unpacked, f3 = struct.unpack("<IIII", h)
            payload = enc_chunked(blob[16:], 0x8000)
            app = lz4_block_decompress(payload, expect=unpacked)
            fn = f"sdram_{load:08x}.bin"
            with open(os.path.join(outdir, fn), "wb") as f:
                f.write(app)
            rec["apu_header"] = {"field0": hex(f0), "load": hex(load), "unpacked_size": unpacked, "field3": hex(f3)}
            rec["unpacked_file"] = fn
            print(f"  sdram.apu: load 0x{load:08x}, LZ4 {len(payload)} -> {len(app)} bytes "
                  f"(header field0 0x{f0:x}) -> {fn}")
        elif e["name"].endswith(".res") and len(blob) >= 32:
            sub = unpack_respack(blob)
            subdir = os.path.join(outdir, e["name"].replace(".", "_"))
            os.makedirs(subdir, exist_ok=True)
            rec["respack"] = {"header_crc_ok": sub["header_crc_ok"], "list_crc_ok": sub["list_crc_ok"],
                              "files": []}
            bad = 0
            for s in sub["entries"]:
                with open(os.path.join(subdir, s["name"]), "wb") as f:
                    f.write(s.pop("data"))
                bad += not s["data_crc_ok"]
                rec["respack"]["files"].append(s)
            print(f"  {e['name']}: resource pack, {len(sub['entries'])} files, header CRC "
                  f"{'OK' if sub['header_crc_ok'] else 'BAD'}, list CRC {'OK' if sub['list_crc_ok'] else 'BAD'}, "
                  f"{len(sub['entries']) - bad} data CRCs OK -> {subdir}/")
        else:
            print(f"  {e['name']}: {e['size']} bytes @0x{e['offset']:06x} (raw)")
        manifest["files"].append(rec)
    with open(os.path.join(outdir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
