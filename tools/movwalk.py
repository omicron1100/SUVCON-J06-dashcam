#!/usr/bin/env python3
"""Read-only QuickTime/MP4 atom walker for fingerprinting a dash cam's muxer.

Usage: python3 -I movwalk.py FILE
Prints the atom tree (types, offsets, sizes), hex of small leaf atoms of interest,
the avcC record with parsed SPS fields, and any printable strings found in
non-mdat atoms. Never writes to the file.
"""
import os
import struct
import sys

CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"udta", b"edts",
              b"dinf", b"meta", b"ilst", b"tref", b"gmhd"}
DUMP_FULL = {b"ftyp", b"mvhd", b"tkhd", b"mdhd", b"hdlr", b"vmhd", b"smhd",
             b"dref", b"elst", b"udta", b"meta", b"free", b"skip", b"wide",
             b"uuid", b"gps ", b"stts", b"stss"}


def hexdump(b, base=0, limit=512):
    out = []
    for i in range(0, min(len(b), limit), 16):
        chunk = b[i:i + 16]
        hx = " ".join(f"{c:02x}" for c in chunk)
        asc = "".join(chr(c) if 32 <= c < 127 else "." for c in chunk)
        out.append(f"      {base + i:08x}: {hx:<47}  {asc}")
    if len(b) > limit:
        out.append(f"      ... ({len(b) - limit} more bytes)")
    return "\n".join(out)


class BitReader:
    def __init__(self, data):
        # strip emulation prevention bytes
        rb = bytearray()
        zeros = 0
        for c in data:
            if zeros >= 2 and c == 3:
                zeros = 0
                continue
            rb.append(c)
            zeros = zeros + 1 if c == 0 else 0
        self.d = bytes(rb)
        self.pos = 0

    def u(self, n):
        v = 0
        for _ in range(n):
            byte = self.d[self.pos >> 3]
            v = (v << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def ue(self):
        z = 0
        while self.u(1) == 0:
            z += 1
        return (1 << z) - 1 + (self.u(z) if z else 0)

    def se(self):
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def parse_sps(sps):
    r = BitReader(sps[1:])
    f = {}
    f["profile_idc"] = r.u(8)
    f["constraint_flags"] = f"{r.u(8):08b}"
    f["level_idc"] = r.u(8)
    f["sps_id"] = r.ue()
    if f["profile_idc"] in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        f["chroma_format_idc"] = r.ue()
        if f["chroma_format_idc"] == 3:
            r.u(1)
        f["bit_depth_luma"] = r.ue() + 8
        f["bit_depth_chroma"] = r.ue() + 8
        r.u(1)
        f["seq_scaling_matrix_present"] = r.u(1)
        if f["seq_scaling_matrix_present"]:
            return f  # don't bother parsing scaling lists
    f["log2_max_frame_num"] = r.ue() + 4
    f["pic_order_cnt_type"] = r.ue()
    if f["pic_order_cnt_type"] == 0:
        f["log2_max_poc_lsb"] = r.ue() + 4
    elif f["pic_order_cnt_type"] == 1:
        return f
    f["max_num_ref_frames"] = r.ue()
    f["gaps_in_frame_num_allowed"] = r.u(1)
    w = r.ue() + 1
    h = r.ue() + 1
    f["frame_mbs_only"] = r.u(1)
    if not f["frame_mbs_only"]:
        r.u(1)
    f["direct_8x8_inference"] = r.u(1)
    f["mb_size"] = f"{w}x{h} MBs = {w * 16}x{h * 16 * (2 - f['frame_mbs_only'])} px"
    f["frame_cropping"] = r.u(1)
    if f["frame_cropping"]:
        f["crop_lrtb"] = (r.ue(), r.ue(), r.ue(), r.ue())
    f["vui_present"] = r.u(1)
    if f["vui_present"]:
        if r.u(1):  # aspect_ratio_info_present
            idc = r.u(8)
            f["aspect_ratio_idc"] = idc
            if idc == 255:
                f["sar"] = (r.u(16), r.u(16))
        if r.u(1):  # overscan_info_present
            r.u(1)
        if r.u(1):  # video_signal_type_present
            f["video_format"] = r.u(3)
            f["full_range"] = r.u(1)
            if r.u(1):
                f["colour"] = (r.u(8), r.u(8), r.u(8))
        if r.u(1):  # chroma_loc
            r.ue(); r.ue()
        if r.u(1):  # timing_info_present
            f["num_units_in_tick"] = r.u(32)
            f["time_scale"] = r.u(32)
            f["fixed_frame_rate"] = r.u(1)
    return f


def parse_pps(pps):
    r = BitReader(pps[1:])
    f = {"pps_id": r.ue(), "sps_id": r.ue(), "entropy_coding": "CABAC" if r.u(1) else "CAVLC"}
    return f


def walk(fh, start, end, depth, strings_out, ctx):
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        size, typ = struct.unpack(">I4s", hdr)
        hlen = 8
        if size == 1:
            size = struct.unpack(">Q", fh.read(8))[0]
            hlen = 16
        elif size == 0:
            size = end - pos
        if size < hlen or pos + size > end + 0:
            print(f"{'  ' * depth}!! bad atom at {pos:#x}: size={size} type={typ!r}")
            break
        tname = typ.decode("latin-1")
        print(f"{'  ' * depth}{tname!r:8} @0x{pos:08x} size={size}")
        body_off = pos + hlen
        body_len = size - hlen
        if typ == b"meta" and depth > 0:
            # full box: 4 bytes version/flags before children (QuickTime 'meta' may not have them)
            fh.seek(body_off)
            peek = fh.read(8)
            if peek[:4] == b"\x00\x00\x00\x00":
                walk(fh, body_off + 4, pos + size, depth + 1, strings_out, ctx)
            else:
                walk(fh, body_off, pos + size, depth + 1, strings_out, ctx)
        elif typ in CONTAINERS:
            if typ == b"udta":
                fh.seek(body_off)
                print(hexdump(fh.read(min(body_len, 1024)), body_off))
            walk(fh, body_off, pos + size, depth + 1, strings_out, ctx)
        elif typ == b"stsd":
            fh.seek(body_off)
            body = fh.read(body_len)
            print(hexdump(body, body_off, 256))
            i = body.find(b"avcC")
            if i >= 0:
                alen = struct.unpack(">I", body[i - 4:i])[0]
                avcc = body[i + 4:i - 4 + alen]
                print(f"{'  ' * depth}  avcC: version={avcc[0]} profile=0x{avcc[1]:02x}({avcc[1]}) "
                      f"compat=0x{avcc[2]:02x} level=0x{avcc[3]:02x}({avcc[3]}) "
                      f"nal_len={1 + (avcc[4] & 3)}")
                p = 5
                nsps = avcc[p] & 0x1f; p += 1
                for _ in range(nsps):
                    l = struct.unpack(">H", avcc[p:p + 2])[0]; p += 2
                    sps = avcc[p:p + l]; p += l
                    print(f"{'  ' * depth}  SPS ({l} B): {sps.hex()}")
                    print(f"{'  ' * depth}    {parse_sps(sps)}")
                npps = avcc[p]; p += 1
                for _ in range(npps):
                    l = struct.unpack(">H", avcc[p:p + 2])[0]; p += 2
                    pps = avcc[p:p + l]; p += l
                    print(f"{'  ' * depth}  PPS ({l} B): {pps.hex()}  {parse_pps(pps)}")
            # strings inside the sample description (compressor name etc.)
            strings_out.append((tname, body))
        elif typ == b"mdat":
            ctx["mdat"] = (body_off, body_len)
        elif typ in (b"stsz", b"stco", b"co64", b"stsc"):
            fh.seek(body_off)
            head = fh.read(min(body_len, 32))
            ver_flags, = struct.unpack(">I", head[:4])
            if typ == b"stsz":
                sample_size, count = struct.unpack(">II", head[4:12])
                print(f"{'  ' * depth}  sample_size={sample_size} count={count}")
            else:
                count, = struct.unpack(">I", head[4:8])
                print(f"{'  ' * depth}  entries={count}")
            if typ in (b"stco", b"co64"):
                ctx.setdefault("chunk_tables", []).append((typ, body_off, body_len))
        elif typ in DUMP_FULL:
            fh.seek(body_off)
            body = fh.read(min(body_len, 4096))
            if typ in (b"free", b"skip", b"wide") and body_len > 64:
                nonzero = sum(1 for c in body if c)
                print(f"{'  ' * depth}  ({body_len} bytes, first 4K has {nonzero} non-zero bytes)")
                print(hexdump(body[:64], body_off))
            else:
                print(hexdump(body, body_off))
            strings_out.append((tname, body))
        pos += size
    return pos


def printable_runs(b, minlen=4):
    runs, cur = [], bytearray()
    for c in b:
        if 32 <= c < 127:
            cur.append(c)
        else:
            if len(cur) >= minlen:
                runs.append(cur.decode())
            cur = bytearray()
    if len(cur) >= minlen:
        runs.append(cur.decode())
    return runs


def main():
    path = sys.argv[1]
    fsize = os.path.getsize(path)
    print(f"# {path}  ({fsize} bytes)")
    strings_out, ctx = [], {}
    with open(path, "rb") as fh:
        end = walk(fh, 0, fsize, 0, strings_out, ctx)
        if end < fsize:
            fh.seek(end)
            tail = fh.read(64)
            print(f"!! {fsize - end} trailing bytes after last atom at 0x{end:x}: {tail[:32].hex()}")
        print("\n# printable strings found in metadata atoms:")
        for name, body in strings_out:
            runs = [s for s in printable_runs(body) if s.strip()]
            if runs:
                print(f"  {name}: {runs[:20]}")
        if "mdat" in ctx:
            off, ln = ctx["mdat"]
            fh.seek(off)
            first = fh.read(256)
            print(f"\n# mdat body @0x{off:x} len={ln}; first 256 bytes:")
            print(hexdump(first, off, 256))
            # Walk length-prefixed NAL units at the start of mdat
            print("\n# leading NAL units in mdat (4-byte length prefixed):")
            fh.seek(off)
            p = off
            for _ in range(12):
                fh.seek(p)
                lb = fh.read(4)
                if len(lb) < 4:
                    break
                nlen = struct.unpack(">I", lb)[0]
                if nlen == 0 or nlen > 8_000_000:
                    print(f"  @0x{p:x}: implausible NAL length {nlen}; stopping")
                    break
                nal = fh.read(min(nlen, 96))
                ntype = nal[0] & 0x1f
                names = {1: "slice", 5: "IDR", 6: "SEI", 7: "SPS", 8: "PPS", 9: "AUD", 12: "filler"}
                print(f"  @0x{p:x}: len={nlen} type={ntype}({names.get(ntype, '?')}) head={nal[:24].hex()}")
                if ntype == 6:
                    print(f"     SEI strings: {printable_runs(nal, 3)}")
                p += 4 + nlen


if __name__ == "__main__":
    main()
