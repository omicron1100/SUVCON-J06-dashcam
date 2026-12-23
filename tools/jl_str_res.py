#!/usr/bin/env python3
"""
JieLi DV17 `str.res` (RU21 bitmap-string table) decoder / encoder.

Layout (little endian):
  0x00  'RU21' 01 01 01 00
  0x08  u32 = 7            (unknown; not the language count)
  0x0c  u32 header crc?
  0x10  u32 first_rec=0x1c, u32 ?, u32 ?
  0x1c  N x 20-byte records: {u32 crc, u16 1, u16 id, u16 w, u16 h, u32 size, u32 off}
        N = 1720 = 8 languages x 215 strings (block order: zh, ja, ?, ?, ?, ?, es, ?)
  data  per-string RLE bitmap:
          byte > 0xC0  -> repeat next byte (byte & 0x3F) times
          else         -> literal byte
        Decoded = ceil(h/8) "pages" x w bytes; each byte = 8 vertical px, bit0 = top.
        1 = foreground (text), 0 = background.
"""
import struct

REC_BASE = 0x1C
REC_SIZE = 20
STRINGS_PER_LANG = 215


def rle_decode(b: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(b):
        c = b[i]
        i += 1
        if c > 0xC0:
            out += bytes([b[i]]) * (c & 0x3F)
            i += 1
        else:
            out.append(c)
    return bytes(out)


def rle_encode(raw: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        v = raw[i]
        run = 1
        while i + run < n and raw[i + run] == v and run < 0x3F:
            run += 1
        if run > 1 or v > 0xC0:
            out += bytes([0xC0 | run, v])
        else:
            out.append(v)
        i += run
    return bytes(out)


def parse(data: bytes):
    first = struct.unpack_from("<I", data, 0x10)[0]
    assert first == REC_BASE, hex(first)
    recs = []
    k = 0
    data_start = None
    while True:
        o = REC_BASE + REC_SIZE * k
        if data_start is not None and o >= data_start:
            break
        crc, one, rid, w, h, sz, off = struct.unpack_from("<IHHHHII", data, o)
        if one != 1:
            break
        data_start = off if data_start is None else min(data_start, off)
        recs.append(dict(idx=k, crc=crc, id=rid, w=w, h=h, size=sz, off=off))
        k += 1
    return recs


def bitmap(data: bytes, rec) -> list:
    """Return h x w list of 0/1."""
    w, h = rec["w"], rec["h"]
    u = rle_decode(data[rec["off"]: rec["off"] + rec["size"]])
    pages = (h + 7) // 8
    assert len(u) == pages * w, (rec, len(u))
    px = [[0] * w for _ in range(h)]
    for p in range(pages):
        for x in range(w):
            b = u[p * w + x]
            if not b:
                continue
            for bit in range(8):
                y = p * 8 + bit
                if y < h and (b >> bit) & 1:
                    px[y][x] = 1
    return px


def pack_bitmap(px) -> bytes:
    h = len(px)
    w = len(px[0]) if h else 0
    pages = (h + 7) // 8
    out = bytearray(pages * w)
    for p in range(pages):
        for x in range(w):
            b = 0
            for bit in range(8):
                y = p * 8 + bit
                if y < h and px[y][x]:
                    b |= 1 << bit
            out[p * w + x] = b
    return bytes(out)
