#!/usr/bin/env python3
"""
jl_xref.py - offline cross-reference helper for the DV17 / AC57xx app image
(work/unpacked/sdram_04000000.bin, loaded at 0x04000000).

Read-only: it never touches the camera, it only reads the extracted image.

Usage examples
  jl_xref.py IMG info
  jl_xref.py IMG strings 'bfu|upgrade'
  jl_xref.py IMG xref 'config\\.bin'          # who references strings matching regex
  jl_xref.py IMG func 0x4012345               # annotated disassembly of enclosing function
  jl_xref.py IMG dis 0x4012345 40             # raw disassembly, 40 instructions
  jl_xref.py IMG callers 0x4012345
  jl_xref.py IMG topcalls 30                  # most-called functions (+ sample string args)
  jl_xref.py IMG imm 0x2faf080                # code that loads a given 32-bit constant
"""
import argparse
import bisect
import collections
import os
import re
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pi32v2  # noqa: E402


# Functions identified by hand (address -> name); evidence in notes/analysis.md
KNOWN = {
    0x040035e2: "printf",
    0x040058ac: "fopen",
    0x0400593a: "flen",
    0x0400598c: "fread",
    0x04005a76: "fclose",
    0x04003708: "malloc",
    0x04004e20: "free",
    0x0407e7ca: "memset",
}


class Image:
    def __init__(self, path, base):
        self.path = path
        self.base = base
        self.buf = open(path, "rb").read()
        self.end = base + len(self.buf)
        self.names = dict(KNOWN)
        self._strings()
        self._sweep()

    # ------------------------------------------------------------------ data
    def contains(self, a):
        return self.base <= a < self.end

    def u32(self, a):
        return struct.unpack_from("<I", self.buf, a - self.base)[0]

    def _strings(self, minlen=3):
        self.str_starts = []
        self.str_text = {}
        for m in re.finditer(rb"[\x20-\x7e\t\r\n]{%d,}\x00" % minlen, self.buf):
            a = self.base + m.start()
            self.str_starts.append(a)
            self.str_text[a] = m.group()[:-1].decode("latin-1")

    def string_at(self, a):
        """string containing address a (handles tail-merged references)"""
        i = bisect.bisect_right(self.str_starts, a) - 1
        if i < 0:
            return None
        s = self.str_starts[i]
        t = self.str_text[s]
        if s <= a < s + len(t):
            return t[a - s:]
        if a == s + len(t):   # pointer to the terminating NUL (empty string)
            return ""
        return None

    # ------------------------------------------------------------------ code
    def _sweep(self):
        self.insns = []
        self.by_addr = {}
        self.calls = collections.defaultdict(list)      # target -> [site]
        self.imm_loads = collections.defaultdict(list)  # value -> [site]
        self.prologues = set()
        last_l = {}   # reg -> (addr, low16) for .l/.h pairs
        for ins in pi32v2.sweep(self.buf, 0, self.base):
            self.insns.append(ins)
            self.by_addr[ins.addr] = ins
            k = ins.kind
            if k == "call" and ins.target is not None:
                self.calls[ins.target].append(ins.addr)
            elif k == "prologue":
                self.prologues.add(ins.addr)
            elif k == "imm" and ins.imm is not None:
                self.imm_loads[ins.imm].append(ins.addr)
                last_l[ins.reg] = (ins.addr, ins.imm & 0xFFFF)
            elif k == "imml":
                last_l[ins.reg] = (ins.addr, ins.imm)
            elif k == "immh" and ins.reg in last_l:
                la, lo = last_l.pop(ins.reg)
                if ins.addr - la <= 24:
                    v = (ins.imm << 16) | lo
                    self.imm_loads[v].append(ins.addr)
                    ins.imm = v
        self.insn_addrs = [i.addr for i in self.insns]
        starts = set(t for t in self.calls if self.contains(t)) | self.prologues
        # also treat raw data words that point at a prologue as function pointers
        self.fptrs = collections.defaultdict(list)
        for off in range(0, len(self.buf) - 3, 4):
            v = struct.unpack_from("<I", self.buf, off)[0]
            if v in self.prologues or (v in self.calls and self.contains(v)):
                self.fptrs[v].append(self.base + off)
        self.func_starts = sorted(starts)
        self._derive()

    # ------------------------------------------------- constant propagation
    _RX = [
        ("movi", re.compile(r"^r(\d+) = (-?0x[0-9a-f]+|-?\d+)(  #)?$")),
        ("movl", re.compile(r"^r(\d+)\.l = (0x[0-9a-f]+)(  #)?$")),
        ("movh", re.compile(r"^r(\d+)\.h = (0x[0-9a-f]+)(  #)?$")),
        ("mov", re.compile(r"^r(\d+) = r(\d+)(  #)?$")),
        ("addi", re.compile(r"^r(\d+) = r(\d+) \+ (\d+|0x[0-9a-f]+)(  #)?$")),
        ("addi", re.compile(r"^r(\d+) = r(\d+) ([+-]0x[0-9a-f]+)$")),
        ("subi", re.compile(r"^r(\d+) = r(\d+) - (0x[0-9a-f]+)$")),
        ("addself", re.compile(r"^r(\d+) \+= (-?\d+)$")),
        ("addr", re.compile(r"^r(\d+) \+= r(\d+)(  #)?$")),
        ("add3", re.compile(r"^r(\d+) = r(\d+) \+ r(\d+)(  #)?$")),
        ("pair", re.compile(r"^r(\d+)_r(\d+) = r(\d+)_r(\d+)(  #)?$")),
        ("wr", re.compile(r"^r(\d+)(\.[lhb0-3]+)? [-+*&|^<>~]*= ")),
    ]

    def _derive(self):
        """Forward constant propagation inside straight-line code.  Records every
        value materialised in a register (incl. base+offset address arithmetic)
        in self.vals[value] -> [site], and stores ins.val for annotation."""
        self.vals = collections.defaultdict(list)
        fs = set(self.func_starts)
        regs = {}
        for ins in self.insns:
            if ins.addr in fs:
                regs = {}
            t = ins.text
            ins_val = None
            if ins.kind == "call" or t.startswith("call "):
                for r in range(4):
                    regs.pop(r, None)
                continue
            if t.startswith("?"):
                continue
            for op, rx in self._RX:
                m = rx.match(t)
                if not m:
                    continue
                g = m.groups()
                if op == "movi":
                    v = int(g[1], 0) & 0xFFFFFFFF
                    if ins.kind == "immh" and ins.imm is not None:   # combined .l/.h pair
                        v = ins.imm
                    regs[int(g[0])] = ins_val = v
                elif op == "movl":
                    regs[int(g[0])] = ins_val = int(g[1], 16)
                elif op == "movh":
                    rd = int(g[0])
                    lo = regs.get(rd, 0) & 0xFFFF
                    regs[rd] = ins_val = (int(g[1], 16) << 16) | lo
                elif op == "mov":
                    rd, rs = int(g[0]), int(g[1])
                    if rs in regs:
                        regs[rd] = regs[rs]
                    else:
                        regs.pop(rd, None)
                elif op in ("addi", "subi"):
                    rd, rs, k = int(g[0]), int(g[1]), int(g[2], 0)
                    if op == "subi":
                        k = -k
                    if rs in regs:
                        regs[rd] = ins_val = (regs[rs] + k) & 0xFFFFFFFF
                    else:
                        regs.pop(rd, None)
                elif op == "addself":
                    rd, k = int(g[0]), int(g[1])
                    if rd in regs:
                        regs[rd] = ins_val = (regs[rd] + k) & 0xFFFFFFFF
                elif op == "addr":
                    rd, rs = int(g[0]), int(g[1])
                    if rd in regs and rs in regs:
                        regs[rd] = ins_val = (regs[rd] + regs[rs]) & 0xFFFFFFFF
                    else:
                        regs.pop(rd, None)
                elif op == "add3":
                    rd, ra, rb = int(g[0]), int(g[1]), int(g[2])
                    if ra in regs and rb in regs:
                        regs[rd] = ins_val = (regs[ra] + regs[rb]) & 0xFFFFFFFF
                    else:
                        regs.pop(rd, None)
                elif op == "pair":
                    d1, d0, s1, s0 = (int(x) for x in g[:4])
                    for d, s_ in ((d0, s0), (d1, s1)):
                        if s_ in regs:
                            regs[d] = regs[s_]
                        else:
                            regs.pop(d, None)
                elif op == "wr":
                    regs.pop(int(g[0]), None)
                break
            else:
                # a load into rX ("rX = [..]" / "rX = h[..]" etc.)
                m = re.match(r"^r(\d+) = ", t)
                if m:
                    regs.pop(int(m.group(1)), None)
            if ins_val is not None:
                ins.val = ins_val
                self.vals[ins_val].append(ins.addr)

    def func_of(self, a):
        i = bisect.bisect_right(self.func_starts, a) - 1
        return self.func_starts[i] if i >= 0 else None

    def func_end(self, start):
        i = bisect.bisect_right(self.func_starts, start)
        return self.func_starts[i] if i < len(self.func_starts) else self.end

    def data_ptrs_to(self, lo, hi):
        """aligned 32-bit little-endian words in [lo, hi)"""
        out = []
        for off in range(0, len(self.buf) - 3, 4):
            v = struct.unpack_from("<I", self.buf, off)[0]
            if lo <= v < hi:
                out.append((self.base + off, v))
        return out

    # ------------------------------------------------------------ rendering
    def describe(self, v):
        if not self.contains(v):
            return None
        s = self.string_at(v)
        if s is not None:
            return f'"{shorten(s)}"'
        if v in self.prologues or v in self.calls:
            return f"&{self.names.get(v, f'func_{v:08x}')}"
        return f"->{v:#x} [{self.u32(v & ~3):#010x}]"

    def annotate(self, ins):
        note = ""
        v = getattr(ins, "val", None)
        if v is not None and self.contains(v):
            d = self.describe(v)
            derived = "" if ins.kind in ("imm", "immh") else f"= {v:#x} "
            note = f"  ; {derived}{d}"
        elif ins.kind == "call" and ins.target is not None:
            nm = self.names.get(ins.target)
            note = f"  ; {nm}" if nm else ""
        return note

    def render(self, start, end, maxn=100000):
        i = bisect.bisect_left(self.insn_addrs, start)
        n = 0
        lines = []
        while i < len(self.insns) and self.insns[i].addr < end and n < maxn:
            ins = self.insns[i]
            mark = ">" if ins.addr in self.calls or ins.addr in self.fptrs else " "
            lines.append(f"{mark}{ins.addr:08x}: {ins.raw.hex(' '):<18} {ins.text}{self.annotate(ins)}")
            i += 1
            n += 1
        return lines

    def func_summary(self, start):
        end = self.func_end(start)
        strs, calls = [], []
        i = bisect.bisect_left(self.insn_addrs, start)
        while i < len(self.insns) and self.insns[i].addr < end:
            ins = self.insns[i]
            v = getattr(ins, "val", None)
            if v is not None and self.contains(v):
                s = self.string_at(v)
                if s is not None:
                    strs.append(s)
            if ins.kind == "call":
                calls.append(ins.target)
            i += 1
        return end, strs, calls


def shorten(s, n=70):
    s = s.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return s if len(s) <= n else s[: n - 3] + "..."


def parse_addr(x):
    return int(x, 0)


def cmd_info(img, a):
    nunk = sum(1 for i in img.insns if i.text.startswith("?"))
    print(f"image   {img.path}  base {img.base:#x}  size {len(img.buf):#x}")
    print(f"insns   {len(img.insns)} (undecoded {nunk}, {100*nunk/len(img.insns):.1f}%)")
    print(f"funcs   {len(img.func_starts)}  (prologues {len(img.prologues)}, call targets {len(img.calls)})")
    print(f"strings {len(img.str_starts)}")
    # coarse code/data map: per 16 KiB, share of undecoded + prologue count
    print("\n16K-block map: undecoded% / prologues / string bytes%")
    blk = 0x4000
    for b in range(img.base, img.end, blk):
        ins = [i for i in img.insns[bisect.bisect_left(img.insn_addrs, b):bisect.bisect_left(img.insn_addrs, b + blk)]]
        unk = sum(1 for i in ins if i.text.startswith("?"))
        pro = sum(1 for p in img.prologues if b <= p < b + blk)
        sb = 0
        j = bisect.bisect_left(img.str_starts, b)
        while j < len(img.str_starts) and img.str_starts[j] < b + blk:
            sb += len(img.str_text[img.str_starts[j]]) + 1
            j += 1
        print(f"  {b:08x}  {100*unk/max(1,len(ins)):5.1f}%  {pro:4d}  {100*sb/blk:5.1f}%")


def cmd_strings(img, a):
    rx = re.compile(a.pattern, re.I) if a.pattern else None
    for s in img.str_starts:
        t = img.str_text[s]
        if rx and not rx.search(t):
            continue
        nref = len(img.vals.get(s, []))
        print(f"{s:08x}  coderefs={nref:<3d} {shorten(t, 100)}")


def _targets_for(img, pattern):
    try:
        addr = int(pattern, 0)
        return [(addr, img.string_at(addr) or "")]
    except ValueError:
        pass
    rx = re.compile(pattern, re.I)
    out = []
    for s in img.str_starts:
        t = img.str_text[s]
        m = rx.search(t)
        if m:
            out.append((s, t))
            # references may point into the middle of a tail-merged string
            for k in range(1, len(t)):
                if rx.search(t[k:]) and (s + k) in img.vals:
                    out.append((s + k, t[k:]))
    return out


def cmd_xref(img, a):
    targets = _targets_for(img, a.pattern)
    dptr = None
    for addr, text in targets:
        code = img.vals.get(addr, [])
        if dptr is None:
            dptr = collections.defaultdict(list)
            for off in range(0, len(img.buf) - 3, 4):
                v = struct.unpack_from("<I", img.buf, off)[0]
                if img.contains(v):
                    dptr[v].append(img.base + off)
        data = dptr.get(addr, [])
        print(f"\n== {addr:08x} \"{shorten(text, 90)}\"  code refs {len(code)}, data refs {len(data)}")
        for site in code:
            f = img.func_of(site)
            end, strs, calls = img.func_summary(f) if f else (None, [], [])
            print(f"  code {site:08x} in func {f:08x} (len {end - f:#x}, {len(calls)} calls)")
            if a.context:
                for s in strs[:a.context]:
                    print(f"        str: {shorten(s, 90)}")
        for site in data:
            print(f"  data {site:08x}  (code refs to that table slot: {len(img.imm_loads.get(site, []))})")


def cmd_func(img, a):
    addr = parse_addr(a.addr)
    f = img.func_of(addr)
    end = img.func_end(f)
    callers = img.calls.get(f, [])
    print(f"func {f:08x} .. {end:08x}  ({end - f:#x} bytes)  callers: {len(callers)}"
          f" {' '.join(f'{c:08x}' for c in callers[:8])}{' ...' if len(callers) > 8 else ''}"
          f"  fptr slots: {' '.join(f'{p:08x}' for p in img.fptrs.get(f, [])[:6])}")
    for line in img.render(f, end, a.max):
        print(line)


def cmd_dis(img, a):
    addr = parse_addr(a.addr)
    for line in img.render(addr, img.end, a.count):
        print(line)


def cmd_callers(img, a):
    t = parse_addr(a.addr)
    for site in img.calls.get(t, []):
        f = img.func_of(site)
        _, strs, _ = img.func_summary(f)
        print(f"{site:08x} in {f:08x}  {('| ' + shorten(strs[0], 80)) if strs else ''}")
    for p in img.fptrs.get(t, []):
        print(f"fptr slot {p:08x}")


def last_r0_string(img, site, window=40):
    """string loaded into r0 shortly before a call site (format-string heuristic)"""
    i = bisect.bisect_left(img.insn_addrs, site) - 1
    lo = site - window
    while i >= 0 and img.insns[i].addr >= lo:
        ins = img.insns[i]
        if ins.kind == "call":
            return None
        if ins.kind in ("imm", "immh") and ins.reg == 0 and ins.imm is not None:
            return img.string_at(ins.imm) if img.contains(ins.imm) else None
        i -= 1
    return None


def cmd_topcalls(img, a):
    ranked = sorted(img.calls.items(), key=lambda kv: -len(kv[1]))[: a.n]
    for t, sites in ranked:
        samples = []
        for s in sites:
            r = last_r0_string(img, s)
            if r:
                samples.append(shorten(r, 40))
            if len(samples) >= 3:
                break
        print(f"{t:08x}  {len(sites):5d} calls   " + " | ".join(samples))


def cmd_imm(img, a):
    v = parse_addr(a.value)
    for site in img.vals.get(v, []):
        f = img.func_of(site)
        print(f"{site:08x} in func {f:08x}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image")
    ap.add_argument("--base", type=parse_addr, default=0x04000000)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info")
    p = sub.add_parser("strings"); p.add_argument("pattern", nargs="?")
    p = sub.add_parser("xref"); p.add_argument("pattern"); p.add_argument("--context", type=int, default=0)
    p = sub.add_parser("func"); p.add_argument("addr"); p.add_argument("--max", type=int, default=400)
    p = sub.add_parser("dis"); p.add_argument("addr"); p.add_argument("count", type=int, nargs="?", default=40)
    p = sub.add_parser("callers"); p.add_argument("addr")
    p = sub.add_parser("topcalls"); p.add_argument("n", type=int, nargs="?", default=30)
    p = sub.add_parser("imm"); p.add_argument("value")
    a = ap.parse_args()
    img = Image(a.image, a.base)
    {"info": cmd_info, "strings": cmd_strings, "xref": cmd_xref, "func": cmd_func, "dis": cmd_dis,
     "callers": cmd_callers, "topcalls": cmd_topcalls, "imm": cmd_imm}[a.cmd](img, a)


if __name__ == "__main__":
    main()
