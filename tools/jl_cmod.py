#!/usr/bin/env python3
"""
jl_cmod.py - build a C mod for the SUVCON / JieLi DV17 dash cam (see c_patches/dv17_mod.h).

  python3 tools/jl_cmod.py c_patches/mods/key_counter.c [more.c ...] [--name key_counter]
        [--base 0x05FF0000] [--image work/mod/final/sdram_custom_v7b.bin]

Output in work/cmod/<name>/:
  <name>.json   blob + patch list consumed by `jl_ram_patch.py --mod` (live, volatile RAM test)
  <name>.lst    disassembly of the linked mod, for review
  <name>.elf    linked ELF

Offline only: compiles with JieLi's clang (pi32v2), links at --base, reads the hook records the
MOD_HOOK_* macros leave in the .mod_hooks section, and checks every hook site against --image:
  PTR  hook: the 32-bit word at the site must equal the declared old pointer.
  CALL hook: the site must be a 4-byte `call old`. If the mod is out of direct-call range (+-4 MiB,
             always the case for the default top-of-RAM base) the site is redirected to a 10-byte
             veneer `[--sp] = rets; call fn (32-bit); pc = [sp++]` in the unused GC2053 code cave.
             (Hooked functions must take <= 4 arguments: the veneer moves sp by 4.)
  INIT hook: recorded for the boot loader; a live RAM test cannot call it (FB08 "jump" is blocked).
"""
import argparse
import json
import os
import re
import struct
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TC = os.path.join(ROOT, "toolchain/jieli-linux-toolchains-20260730.1/pi32v2/bin")
CFLAGS = ["-target", "pi32v2", "-Os", "-ffreestanding", "-fno-builtin", "-Wall", "-Wextra",
          "-I", os.path.join(ROOT, "c_patches")]
DEFAULT_BASE = 0x05FF0000       # top 64 KiB of SDRAM (heap grows up from 0x04483360)
MOD_LIMIT = 0x05FFFFE0          # sbrk limit in stock firmware (0x0400368c)
VENEER_POOL = (0x040218A0, 0x04021938)   # unused tail of the disabled GC2053 driver (docs/ARCHITECTURE.md 5.B)
DEFAULT_IMAGE = os.path.join(ROOT, "work/mod/final/sdram_custom_v7b.bin")
SDRAM_BASE = 0x04000000

RUNTIME_C = r"""
/* libcalls the compiler may emit for struct copies / zeroing; kept local so the mod stays position-free */
typedef unsigned int size_t;
void *memcpy(void *d, const void *s, size_t n) { char *a = d; const char *b = s; while (n--) *a++ = *b++; return d; }
void *memmove(void *d, const void *s, size_t n) {
    char *a = d; const char *b = s;
    if (a < b) { while (n--) *a++ = *b++; } else { a += n; b += n; while (n--) *--a = *--b; }
    return d;
}
void *memset(void *d, int c, size_t n) { char *a = d; while (n--) *a++ = (char)c; return d; }
"""


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"FAILED: {' '.join(cmd)}\n{r.stdout}{r.stderr}")
    return r.stdout


def parse_elf(data):
    """minimal ELF32 LE reader: sections by name -> (addr, offset, size, type, flags), symbols"""
    shoff, = struct.unpack_from("<I", data, 0x20)
    shentsize, shnum, shstrndx = struct.unpack_from("<HHH", data, 0x2E)
    raw = [struct.unpack_from("<IIIIIIIIII", data, shoff + i * shentsize) for i in range(shnum)]
    strtab_off = raw[shstrndx][4]

    def cstr(off):
        return data[off:data.index(b"\0", off)].decode()
    secs = {}
    for name_off, typ, flags, addr, off, size, link, info, align, entsize in raw:
        secs[cstr(strtab_off + name_off)] = (addr, off, size, typ, flags, link)
    syms = {}
    if ".symtab" in secs:
        _, off, size, _, _, link = secs[".symtab"]
        stroff = raw[link][4]
        for k in range(size // 16):
            nm, val, sz, inf, oth, shn = struct.unpack_from("<IIIBBH", data, off + 16 * k)
            if nm and (inf & 0xF) in (1, 2):   # OBJECT / FUNC
                syms[cstr(stroff + nm)] = val
    return secs, syms


def call_target(site, b):
    """decode a 4-byte pi32v2 `call imm` (b0 = 0x80 | off[21:16], b1 = 0xea, off[15:0]); None otherwise"""
    if len(b) != 4 or b[1] != 0xEA or (b[0] & 0xC0) != 0x80:
        return None
    off = ((b[0] & 0x3F) << 16) | b[2] | (b[3] << 8)
    if off & 0x200000:
        off -= 0x400000
    return site + 4 + 2 * off


def enc_call(site, dst):
    off = (dst - (site + 4)) // 2
    assert (dst - site) % 2 == 0 and -0x200000 <= off < 0x200000, "out of call range"
    off &= 0x3FFFFF
    return bytes([0x80 | (off >> 16), 0xEA, off & 0xFF, (off >> 8) & 0xFF])


def enc_veneer(at, fn):
    rel = (fn - (at + 2 + 6)) & 0xFFFFFFFF
    return b"\x10\x04" + b"\x80\xff" + struct.pack("<I", rel) + b"\x00\x04"   # push rets; call fn; pop pc


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sources", nargs="+")
    ap.add_argument("--name")
    ap.add_argument("--base", type=lambda x: int(x, 0), default=DEFAULT_BASE)
    ap.add_argument("--image", default=DEFAULT_IMAGE, help="SDRAM image the hooks are checked against")
    a = ap.parse_args()
    name = a.name or os.path.splitext(os.path.basename(a.sources[0]))[0]
    out = os.path.join(ROOT, "work/cmod", name)
    os.makedirs(out, exist_ok=True)
    if a.base % 4 or not (SDRAM_BASE <= a.base < MOD_LIMIT):
        sys.exit(f"bad --base {a.base:#x}")

    rt = os.path.join(out, "mod_runtime.c")
    open(rt, "w").write(RUNTIME_C)
    objs = []
    for src in list(a.sources) + [rt]:
        obj = os.path.join(out, os.path.splitext(os.path.basename(src))[0] + ".o")
        run([os.path.join(TC, "clang")] + CFLAGS + ["-c", src, "-o", obj])
        objs.append(obj)
    ld = os.path.join(out, "mod.ld")
    open(ld, "w").write(f"""
SECTIONS {{
  . = {a.base:#x};
  .text   : {{ *(.text*) }}
  .rodata : {{ *(.rodata*) }}
  .data   : {{ *(.data*) *(.sdata*) }}
  .bss    : {{ *(.bss*) *(.sbss*) *(COMMON) }}
  _mod_end = .;
  .mod_hooks 0 (INFO) : {{ KEEP(*(.mod_hooks)) }}
  /DISCARD/ : {{ *(.comment) }}
}}
""")
    elf = os.path.join(out, name + ".elf")
    run([os.path.join(TC, "ld"), "-T", ld, *objs, "-o", elf])
    data = open(elf, "rb").read()
    secs, syms = parse_elf(data)
    lst = run([os.path.join(TC, "objdump"), "-d", elf])
    open(os.path.join(out, name + ".lst"), "w").write(lst)

    # blob = every allocated section, base .. end (bss zero-filled)
    end = a.base
    blob = bytearray()
    for sname, (addr, off, size, typ, flags, _) in sorted(secs.items(), key=lambda kv: kv[1][0]):
        if not (flags & 2) or size == 0:          # SHF_ALLOC
            continue
        if addr < a.base:
            sys.exit(f"section {sname} at {addr:#x} below base")
        blob += bytes(addr - (a.base + len(blob)))
        blob += bytes(size) if typ == 8 else data[off:off + size]   # SHT_NOBITS
        end = a.base + len(blob)
    if end > MOD_LIMIT:
        sys.exit(f"mod too big: ends {end:#x} > {MOD_LIMIT:#x}")

    # hooks
    hooks = []
    if ".mod_hooks" in secs:
        _, off, size, *_ = secs[".mod_hooks"]
        for k in range(size // 16):
            hooks.append(struct.unpack_from("<IIII", data, off + 16 * k))
    img = open(a.image, "rb").read() if a.image and os.path.exists(a.image) else None

    def img_bytes(addr, n):
        if img is None:
            return None
        return img[addr - SDRAM_BASE: addr - SDRAM_BASE + n]

    rev = {v: k for k, v in syms.items()}
    patches = [{"desc": f"mod {name}: code+data ({len(blob)} B)", "addr": a.base, "old": None, "new": blob.hex()}]
    veneer_at = VENEER_POOL[0]
    inits = []
    for kind, site, old, fn in hooks:
        fname = rev.get(fn, f"{fn:#x}")
        if kind == 3:
            inits.append(fn)
            continue
        if not (a.base <= fn < end):
            sys.exit(f"hook target {fname} {fn:#x} is outside the mod")
        if kind == 1:
            cur = img_bytes(site, 4)
            if cur is not None and struct.unpack("<I", cur)[0] != old:
                sys.exit(f"PTR hook {site:#x}: image holds {struct.unpack('<I', cur)[0]:#x}, mod expects {old:#x}")
            patches.append({"desc": f"hook ptr {site:#x} -> {fname}", "addr": site,
                            "old": struct.pack("<I", old).hex(), "new": struct.pack("<I", fn).hex()})
        elif kind == 2:
            cur = img_bytes(site, 4)
            if cur is not None and call_target(site, cur) != old:
                sys.exit(f"CALL hook {site:#x}: image has {cur.hex()} (not `call {old:#x}`)")
            orig = cur if cur is not None else enc_call(site, old)
            try:
                new = enc_call(site, fn)
            except AssertionError:
                if veneer_at + 10 > VENEER_POOL[1]:
                    sys.exit("veneer pool exhausted")
                v = enc_veneer(veneer_at, fn)
                patches.append({"desc": f"veneer {veneer_at:#x} -> {fname}", "addr": veneer_at,
                                "old": img_bytes(veneer_at, 10).hex() if img else None, "new": v.hex()})
                new = enc_call(site, veneer_at)
                veneer_at += 10
            patches.append({"desc": f"hook call {site:#x} -> {fname}", "addr": site, "old": orig.hex(),
                            "new": new.hex()})
        else:
            sys.exit(f"unknown hook kind {kind}")
    res = {"name": name, "base": a.base, "end": end, "size": len(blob), "image": os.path.relpath(a.image, ROOT),
           "symbols": {k: v for k, v in sorted(syms.items(), key=lambda kv: kv[1])},
           "init": inits, "patches": patches}
    path = os.path.join(out, name + ".json")
    json.dump(res, open(path, "w"), indent=1)
    print(f"{name}: {len(blob)} B at {a.base:#010x}..{end:#010x}, {len(hooks)} hook(s)")
    for p in patches[1:]:
        print(f"  {p['addr']:#010x}  {p['desc']}: {p['old']} -> {p['new']}")
    if inits:
        print("  MOD_INIT functions (boot loader only): " + ", ".join(rev.get(f, hex(f)) for f in inits))
    print(f"wrote {os.path.relpath(path, ROOT)} and {name}.lst")


if __name__ == "__main__":
    main()
