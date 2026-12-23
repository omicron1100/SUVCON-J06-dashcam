#!/usr/bin/env python3
"""
jl_fwmap.py - whole-firmware control-flow map for the SUVCON / JieLi DV17 app image.

Read-only and offline: it only reads an SDRAM image file (default: the stock
work/unpacked/sdram_04000000.bin, or a patched one such as work/mod/final/sdram_custom_v7b.bin).

It disassembles the code with JieLi's own objdump (toolchain/.../pi32v2/bin/objdump), then derives
  * functions (call targets, prologues, data/callback pointers, orphan blocks after returns)
  * the call graph (direct calls, tail jumps, indirect calls resolved by constant propagation)
  * string / global references per function
  * the app registry (name + ops {state_machine, event_handler})
  * UI element handler tables ({id, ontouch, onkey, onchange}), matched to .sty layout files
  * start_app() intents and ui_show()/ui_hide() element ids at every call site
  * reachability from the reset/interrupt vectors, data tables and callbacks (dead-code candidates)

Names come from tools/fw_symbols.py (hand-identified) plus auto names (app ops, UI handlers).

Usage:
  jl_fwmap.py [--image IMG] build                # work/fwmap/fwmap.json + work/fwmap/index.html explorer
  jl_fwmap.py func NAME|ADDR                     # annotated disassembly of one function
  jl_fwmap.py callers NAME|ADDR / callees NAME|ADDR
  jl_fwmap.py tree NAME|ADDR [--depth 3] [--up] # call tree down (or caller tree up)
  jl_fwmap.py path FROM TO                      # shortest call path between two functions
  jl_fwmap.py apps | ui | intents | dead | find REGEX
  jl_fwmap.py syms                               # regenerate c_patches/dv17_syms.ld from fw_symbols.py
"""
import argparse
import collections
import hashlib
import json
import os
import pickle
import re
import struct
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import fw_symbols  # noqa: E402

BASE = 0x04000000
OBJDUMP = os.path.join(ROOT, "toolchain/jieli-linux-toolchains-20260730.1/pi32v2/bin/objdump")
DEFAULT_IMAGE = os.path.join(ROOT, "work/unpacked/sdram_04000000.bin")
OUT_DIR = os.path.join(ROOT, "work/fwmap")
STY_FILES = [os.path.join(ROOT, p) for p in ("work/unpacked/res_res/ly.sty", "work/unpacked/audlogo_res/ani.sty")]

# Functions whose constant arguments are worth tabulating at every call site.
ARG_FUNCS = {
    "start_app": 1, "ui_show": 1, "ui_hide": 1, "ui_server_request?": 2, "sys_timeout_add": 3,
    "sys_event_notify": 1, "server_open": 2, "dev_online": 1, "printf": 1, "puts": 1,
}


# ----------------------------------------------------------------------------------------- utilities
def make_elf(code: bytes, base: int) -> bytes:
    """Wrap raw bytes in a minimal ELF32 (machine 0xF1 = pi32v2) so objdump can disassemble it."""
    shstr = b"\0.text\0.shstrtab\0"
    ehsz, phsz, shsz = 52, 32, 40
    off_code = ehsz + phsz
    off_shstr = off_code + len(code)
    off_sh = (off_shstr + len(shstr) + 3) & ~3
    eh = b"\x7fELF" + bytes([1, 1, 1, 0]) + bytes(8)
    eh += struct.pack("<HHIIIIIHHHHHH", 2, 0xF1, 1, base, ehsz, off_sh, 0, ehsz, phsz, 1, shsz, 3, 2)
    ph = struct.pack("<IIIIIIII", 1, off_code, base, base, len(code), len(code), 7, 4)
    sh1 = struct.pack("<IIIIIIIIII", 1, 1, 6, base, off_code, len(code), 0, 0, 2, 0)
    sh2 = struct.pack("<IIIIIIIIII", 7, 3, 0, 0, off_shstr, len(shstr), 0, 0, 1, 0)
    body = eh + ph + code + shstr
    return body + bytes(off_sh - len(body)) + bytes(40) + sh1 + sh2


RE_LINE = re.compile(r"^\s*([0-9a-f]+):\s+((?:[0-9a-f]{2} )+)\s*(.*?)\s*$")
RE_REL = re.compile(r"(?<![\w.])(call|goto) (-?\d+)$")
RE_RET = re.compile(r"^(rts|rti|rte|\{pc(, [^}]*)?\} = \[sp\+\+\]|pc = \[sp\+\+\])$")
RE_PROLOGUE = re.compile(r"^\[--sp\] = (\{rets|rets$)")
RE_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{3,40}\Z")


class Insn:
    __slots__ = ("addr", "size", "text", "kind", "target", "note")

    def __init__(self, addr, size, text):
        self.addr, self.size, self.text = addr, size, text
        self.kind, self.target, self.note = "", None, ""


# --------------------------------------------------------------------------------------------- core
class FwMap:
    def __init__(self, image_path):
        self.image_path = image_path
        self.buf = open(image_path, "rb").read()
        self.end = BASE + len(self.buf)
        self._strings()
        self._disassemble()
        self._functions()
        self._propagate()
        self._data_tables()
        self._graph()
        self._names()

    # ------------------------------------------------------------------------------ data helpers
    def u32(self, a):
        return struct.unpack_from("<I", self.buf, a - BASE)[0] if BASE <= a <= self.end - 4 else None

    def in_image(self, a):
        return BASE <= a < self.end

    def in_code(self, a):
        return BASE <= a < self.code_end

    def _strings(self):
        self.str_at = {}
        for m in re.finditer(rb"[\x20-\x7e\t\r\n]{3,}\x00", self.buf):
            self.str_at[BASE + m.start()] = m.group()[:-1].decode("latin-1")
        self._str_sorted = sorted(self.str_at)

    def string_at(self, a):
        import bisect
        i = bisect.bisect_right(self._str_sorted, a) - 1
        if i < 0:
            return None
        s = self._str_sorted[i]
        t = self.str_at[s]
        return t[a - s:] if s <= a < s + len(t) else None

    # ------------------------------------------------------------------------------ disassembly
    def _disassemble(self):
        tmp = os.path.join(OUT_DIR, "image.elf")
        os.makedirs(OUT_DIR, exist_ok=True)
        open(tmp, "wb").write(make_elf(self.buf, BASE))
        # code ends where the rodata/strings start: last return before the first undecodable insn
        # past 0x0407e000 (stock: 0x0407f3b8)
        self.elf_path = tmp
        insns = self._objdump(BASE, self.end)
        # switch tables: "tbb [rX]" / "tbh [rX]" are followed by an inline table of byte/halfword
        # offsets (target = table + 2*entry). objdump decodes the table as junk and may lose sync
        # after it, so re-disassemble each stretch of code between tables separately.
        self.switch = {}
        for _ in range(3):
            tables = self._find_tables(insns)
            if tables == self.switch:
                break
            self.switch = tables
            insns, cur = [], BASE
            for tb in sorted(tables):
                insns += self._objdump(cur, tb + 2)
                cur = tables[tb]["end"]
            insns += self._objdump(cur, self.end)
        last_ret = None
        for ins in insns:
            if ins.addr < 0x0407E000:
                continue
            if RE_RET.match(ins.text):
                last_ret = ins.addr + ins.size
            if "<unknown" in ins.text:
                break
        self.code_end = last_ret or 0x0407F3B8
        self.insns = [i for i in insns if i.addr < self.code_end]
        self.at = {i.addr: n for n, i in enumerate(self.insns)}
        for ins in self.insns:
            t = ins.text
            m = RE_REL.search(t)
            if m:
                ins.target = ins.addr + ins.size + int(m.group(2))
                if m.group(1) == "call":
                    ins.kind = "call"
                elif t.startswith("goto"):
                    ins.kind = "jmp"
                else:
                    ins.kind = "br"
            elif re.match(r"^(call|callns) r\d+$", t):
                ins.kind = "icall"
            elif re.match(r"^goto r\d+$", t):
                ins.kind = "ijmp"
            elif RE_RET.match(t):
                ins.kind = "ret"
            elif RE_PROLOGUE.match(t):
                ins.kind = "prologue"
            elif ins.addr in self.switch:
                ins.kind = "switch"
                ins.note = "switch: " + ", ".join(f"{k} -> {a:#x}" for k, a in enumerate(self.switch[ins.addr]["targets"]))

    def _objdump(self, lo, hi):
        if hi <= lo:
            return []
        out = subprocess.run([OBJDUMP, "-d", f"--start-address={lo:#x}", f"--stop-address={hi:#x}", self.elf_path],
                             check=True, capture_output=True, text=True, errors="replace").stdout
        res = []
        for line in out.splitlines():
            m = RE_LINE.match(line)
            if m:
                res.append(Insn(int(m.group(1), 16), len(m.group(2).split()), m.group(3).strip()))
        return res

    def _find_tables(self, insns):
        tables = {}
        r_bound = re.compile(r"^ifs? \(r(\d+) (>|>=) (\d+)\) goto")
        for n, ins in enumerate(insns):
            m = re.match(r"^(tbb|tbh) \[r(\d+)\]$", ins.text)
            if not m:
                continue
            wide = m.group(1) == "tbh"
            tab = ins.addr + ins.size
            count = None
            for prev in reversed(insns[max(0, n - 8):n]):
                mb = r_bound.match(prev.text)
                if mb:
                    k = int(mb.group(3))
                    count = k + 1 if mb.group(2) == ">" else k
                    break
            targets = []
            limit = count if count is not None else 512
            k = 0
            while k < limit:
                off = tab + (2 * k if wide else k)
                if count is None and targets and off >= min(targets):
                    break
                e = struct.unpack_from("<H" if wide else "<B", self.buf, off - BASE)[0]
                targets.append(tab + 2 * e)
                k += 1
            size = len(targets) * (2 if wide else 1)
            tables[ins.addr] = {"targets": targets, "end": tab + size + (size & 1)}
        return tables

    # ------------------------------------------------------------------------------ functions
    def _functions(self):
        calls = set(i.target for i in self.insns if i.kind == "call" and self.in_code(i.target))
        branch_t = set(i.target for i in self.insns if i.kind in ("br", "jmp"))
        for tb in self.switch.values():
            branch_t.update(tb["targets"])
        # code addresses referenced from data (aligned words) and from immediate loads
        self.data_code_refs = collections.defaultdict(list)
        for off in range(0, len(self.buf) - 3, 4):
            v = struct.unpack_from("<I", self.buf, off)[0]
            if BASE <= v < self.code_end and v in self.at and not (BASE <= BASE + off < self.code_end):
                self.data_code_refs[v].append(BASE + off)
        self.imm_code_refs = collections.defaultdict(list)
        for ins in self.insns:
            m = re.match(r"^r\d+ = (\d{8,})$", ins.text)
            if m:
                v = int(m.group(1))
                if v in self.at and self.in_code(v):
                    self.imm_code_refs[v].append(ins.addr)
        starts = set(calls) | {BASE} | set(fw_symbols.FUNCS)
        starts |= set(self.imm_code_refs) | set(self.data_code_refs)
        prev = None
        for ins in self.insns:
            if prev is not None:
                after_end = prev.kind in ("ret", "jmp", "ijmp", "switch")
                if ins.kind == "prologue" and (after_end or ins.addr in calls):
                    starts.add(ins.addr)
                elif after_end and ins.addr not in branch_t and ins.text not in ("nop",) \
                        and "<unknown" not in ins.text:
                    starts.add(ins.addr)  # orphan block after a return (unreferenced code)
            prev = ins
        self.starts = sorted(a for a in starts if a in self.at)
        self.func_of_idx = {}
        self.funcs = {}
        for k, s in enumerate(self.starts):
            e = self.starts[k + 1] if k + 1 < len(self.starts) else self.code_end
            self.funcs[s] = {"start": s, "end": e, "size": e - s}
        import bisect
        self._starts_sorted = self.starts
        self._bisect = bisect

    def func_of(self, a):
        i = self._bisect.bisect_right(self._starts_sorted, a) - 1
        return self._starts_sorted[i] if i >= 0 else None

    def func_insns(self, s):
        f = self.funcs[s]
        n = self.at[s]
        out = []
        while n < len(self.insns) and self.insns[n].addr < f["end"]:
            out.append(self.insns[n])
            n += 1
        return out

    # ------------------------------------------------------------------------------ constant propagation
    def _propagate(self):
        """Per-function forward constant propagation (straight-line; reset at branch targets of
        backward jumps is not attempted). Tracks rN = imm / rN = rM (+imm) / sp-relative addresses and
        stack-slot stores, so call sites get their constant arguments and intents."""
        self.call_sites = []           # (site, func, target, args dict, slots for sp-pointer args)
        self.str_refs = collections.defaultdict(set)    # func -> string addrs
        self.data_refs = collections.defaultdict(set)   # func -> data addrs (non-string, non-code)
        self.icall_resolved = {}
        r_imm = re.compile(r"^r(\d+) = (-?\d+)(  #)?$")
        r_mov = re.compile(r"^r(\d+) = r(\d+)$")
        r_addi = re.compile(r"^r(\d+) = (r\d+|sp) ([+-]) (\d+)(  #)?$")
        r_addself = re.compile(r"^r(\d+) \+= (-?\d+)$")
        r_addreg = re.compile(r"^r(\d+) \+= r(\d+)(  #)?$")
        r_st_sp = re.compile(r"^\[sp\+(\d+)\] = r(\d+)$")
        r_st_sp0 = re.compile(r"^\[sp\] = r(\d+)$")
        r_st_reg = re.compile(r"^\[r(\d+)\+(\d+)\] = r(\d+)$")
        r_write = re.compile(r"^(?:r(\d+)(?:_r(\d+))?)(?:\.[lh])? (?:[-+*/&|^<>~]|<<|>>)?=")
        def step(t, regs, slots):
            """apply one instruction to (regs, slots); returns a constant it materialised, if any"""
            m = r_imm.match(t)
            if m:
                v = int(m.group(2)) & 0xFFFFFFFF
                regs[int(m.group(1))] = v
                return v
            m = r_mov.match(t)
            if m:
                src = regs.get(int(m.group(2)))
                regs.pop(int(m.group(1)), None)
                if src is not None:
                    regs[int(m.group(1))] = src
                return src if isinstance(src, int) else None
            m = r_addi.match(t)
            if m:
                d = int(m.group(1))
                src = ("sp", 0) if m.group(2) == "sp" else regs.get(int(m.group(2)[1:]))
                k = int(m.group(4)) * (1 if m.group(3) == "+" else -1)
                regs.pop(d, None)
                if isinstance(src, tuple):
                    regs[d] = ("sp", src[1] + k)
                elif src is not None:
                    regs[d] = (src + k) & 0xFFFFFFFF
                    return regs[d]
                return None
            m = r_addself.match(t)
            if m:
                d = int(m.group(1))
                v = regs.get(d)
                if isinstance(v, int):
                    regs[d] = (v + int(m.group(2))) & 0xFFFFFFFF
                    return regs[d]
                if isinstance(v, tuple):
                    regs[d] = ("sp", v[1] + int(m.group(2)))
                else:
                    regs.pop(d, None)
                return None
            m = r_addreg.match(t)
            if m:
                d, r = int(m.group(1)), int(m.group(2))
                a, b = regs.get(d), regs.get(r)
                if isinstance(a, int) and isinstance(b, int):
                    regs[d] = (a + b) & 0xFFFFFFFF
                    return regs[d]
                regs.pop(d, None)
                return None
            m = r_st_sp.match(t)
            if m:
                slots[int(m.group(1))] = regs.get(int(m.group(2)))
                return None
            m = r_st_sp0.match(t)
            if m:
                slots[0] = regs.get(int(m.group(1)))
                return None
            m = r_st_reg.match(t)
            if m:
                if isinstance(regs.get(int(m.group(1))), tuple):
                    slots[regs[int(m.group(1))][1] + int(m.group(2))] = regs.get(int(m.group(3)))
                return None
            m = r_write.match(t)
            if m:
                regs.pop(int(m.group(1)), None)
                if m.group(2):
                    regs.pop(int(m.group(2)), None)
            return None

        def merge(base, new, into):
            for k in set(base) | set(new):
                if k not in new:
                    into.pop(k, None)
                elif base.get(k, object()) != new[k]:
                    into[k] = new[k]

        for s in self.starts:
            regs = {}
            slots = {}
            pending = None   # first half of a parallel bundle ("insn  #"), applied with its partner
            for ins in self.func_insns(s):
                t = ins.text.replace("\t", " ").strip()
                bundled = t.endswith("#")
                t = t.rstrip("#").strip()
                note = None
                if pending is not None:
                    # both halves read the register state from before the bundle
                    pt, pins = pending
                    ra, sa = dict(regs), dict(slots)
                    na = step(pt, ra, sa)
                    rb, sb = dict(regs), dict(slots)
                    note = step(t, rb, sb)
                    r0_, s0_ = dict(regs), dict(slots)
                    merge(r0_, ra, regs); merge(s0_, sa, slots)
                    merge(r0_, rb, regs); merge(s0_, sb, slots)
                    if isinstance(na, int):
                        self._classify_ref(s, pins, na)
                    pending = None
                    ins.note = ins.note
                    ins.kind = ins.kind
                    ins.text = "|| " + ins.text if not ins.text.startswith("|| ") else ins.text
                elif bundled and ins.kind == "":
                    pending = (t, ins)
                    continue
                else:
                    note = step(t, regs, slots)
                if isinstance(note, int):
                    self._classify_ref(s, ins, note)
                if ins.kind in ("call", "icall", "jmp"):
                    tgt = ins.target
                    if ins.kind == "icall":
                        r = int(re.search(r"r(\d+)$", t).group(1))
                        v = regs.get(r)
                        if isinstance(v, int) and v in self.funcs:
                            tgt = v
                            self.icall_resolved[ins.addr] = v
                    if ins.kind in ("call", "icall") or (ins.kind == "jmp" and tgt in self.funcs and tgt != s):
                        args = {k: regs.get(k) for k in range(4)}
                        sp_slots = {}
                        for k in range(4):
                            if isinstance(args[k], tuple):
                                o = args[k][1]
                                sp_slots[k] = [slots.get(o + 4 * j) for j in range(4)]
                        self.call_sites.append((ins.addr, s, tgt, args, sp_slots))
                    if ins.kind in ("call", "icall"):
                        for k in (0, 1, 2, 3):
                            regs.pop(k, None)
                if ins.kind in ("br", "jmp", "ret", "ijmp"):
                    pass  # keep state across forward branches; good enough for annotation

    def _classify_ref(self, func, ins, v):
        if not self.in_image(v):
            return
        st = self.string_at(v)
        if st is not None and v >= self.code_end and len(st) >= 2:
            self.str_refs[func].add(v)
            ins.note = json.dumps(st[:60])
        elif v in self.funcs:
            ins.note = "&" + self.label(v) if hasattr(self, "names") else f"&{v:#x}"
        elif v >= self.code_end:
            self.data_refs[func].add(v)

    # ------------------------------------------------------------------------------ data tables
    def _data_tables(self):
        # apps: {name, 0, 0, 0, ops, ...} with ops -> {state_machine, event_handler}
        self.apps = []
        for off in range(0, len(self.buf) - 32, 4):
            a = BASE + off
            if a < self.code_end:
                continue
            name = self.u32(a)
            ops = self.u32(a + 16)
            if name is None or ops is None or not self.in_image(name) or not self.in_image(ops):
                continue
            nm = self.string_at(name)
            if not nm or self.str_at.get(name) is None or not RE_IDENT.match(nm):
                continue
            if any(self.u32(a + 4 * k) for k in (1, 2, 3)):
                continue
            f0, f1 = self.u32(ops), self.u32(ops + 4)
            if f0 in self.funcs and (f1 in self.funcs or f1 == 0):
                self.apps.append({"entry": a, "name": nm, "ops": ops, "state_machine": f0, "event_handler": f1,
                                  "prio": self.u32(a + 20), "flags": self.u32(a + 24)})
        # UI element handlers: {id, ontouch, onkey, onchange}
        sty = {}
        for path in STY_FILES:
            if os.path.exists(path):
                d = open(path, "rb").read()
                for o in range(0, len(d) - 12, 4):
                    eid = struct.unpack_from("<I", d, o + 8)[0]
                    if eid and d[o] < 0x20 and eid >> 24 == d[o]:
                        sty.setdefault(eid, (os.path.basename(path), d[o], o))
        self.sty_elems = sty
        imm_vals = set()
        for ins in self.insns:
            for mm in re.finditer(r"(?<![\w+-])(\d{7,})", ins.text):
                imm_vals.add(int(mm.group(1)))
        self.ui_handlers = []
        seen = set()
        for off in range(0, len(self.buf) - 16, 4):
            a = BASE + off
            if a < self.code_end or a in seen:
                continue
            eid, ft, fk, fc = (self.u32(a + 4 * k) for k in range(4))
            fs = (ft, fk, fc)
            if not eid or eid == 0x12345678 or self.in_image(eid) or not any(fs):
                continue
            if not all(f == 0 or f in self.funcs for f in fs):
                continue
            window_like = eid >> 24 == 2 and eid & 0xFFFFFF < 0x100
            if eid not in sty and not window_like and eid not in imm_vals:
                continue
            seen.update(a + 4 * k for k in range(4))
            self.ui_handlers.append({"entry": a, "id": eid, "ontouch": ft, "onkey": fk, "onchange": fc,
                                     "sty": sty.get(eid)})

    # ------------------------------------------------------------------------------ graph
    def _graph(self):
        self.callees = collections.defaultdict(set)
        self.callers = collections.defaultdict(set)
        self.sites_to = collections.defaultdict(list)
        for site, f, tgt, args, slots in self.call_sites:
            if tgt is None:
                continue
            tf = tgt if tgt in self.funcs else None
            if tf is None:
                continue
            self.callees[f].add(tf)
            self.callers[tf].add(f)
            self.sites_to[tf].append(site)
        # reachability
        roots = {BASE}
        for ins in self.insns[:200]:
            m = re.match(r"^reti = (\d+)$", ins.text)
            if m and int(m.group(1)) in self.funcs:
                roots.add(int(m.group(1)))
        roots |= {a for a in self.data_code_refs if a in self.funcs}
        roots |= {a for a in self.imm_code_refs if a in self.funcs}
        self.roots = roots
        reach = set()
        stack = list(roots)
        while stack:
            f = stack.pop()
            if f in reach:
                continue
            reach.add(f)
            stack.extend(self.callees.get(f, ()))
        self.reachable = reach

    # ------------------------------------------------------------------------------ names
    def _names(self):
        self.names = {a: n for a, (n, _) in fw_symbols.FUNCS.items()}
        self.comments = {a: c for a, (_, c) in fw_symbols.FUNCS.items()}
        for app in self.apps:
            for key in ("state_machine", "event_handler"):
                f = app[key]
                if f and f not in self.names:
                    self.names[f] = f"{app['name']}_{key}"
        for h in self.ui_handlers:
            for key in ("ontouch", "onkey", "onchange"):
                f = h[key]
                if f and f not in self.names:
                    self.names[f] = f"ui_{h['id']:08x}_{key}"
        # unique identifier-like log string referenced by exactly one function and printed by it
        owners = collections.defaultdict(set)
        for f, ss in self.str_refs.items():
            for s in ss:
                owners[s].add(f)
        for s, fs in owners.items():
            txt = self.str_at.get(s, "")
            if len(fs) == 1 and RE_IDENT.match(txt) and "_" in txt and txt.lower() == txt:
                f = next(iter(fs))
                if f not in self.names:
                    self.names[f] = txt + "?"
        # re-render notes now that names exist
        for ins in self.insns:
            if ins.note.startswith("&0x"):
                v = int(ins.note[1:], 16)
                ins.note = "&" + self.label(v)

    def label(self, a):
        if a is None:
            return "?"
        if a in getattr(self, "names", {}):
            return self.names[a]
        if a in self.funcs:
            return f"sub_{a:08x}"
        f = self.func_of(a) if self.in_code(a) else None
        if f is not None:
            return f"{self.label(f)}+{a - f:#x}"
        return f"{a:#010x}"

    def resolve(self, x):
        if re.match(r"^(0x)?[0-9a-fA-F]{7,8}$", x):
            a = int(x, 16)
            return self.func_of(a) if a not in self.funcs else a
        for a, n in self.names.items():
            if n.rstrip("?") == x.rstrip("?"):
                return a
        m = re.match(r"^sub_([0-9a-f]{8})$", x)
        if m:
            return int(m.group(1), 16)
        raise SystemExit(f"unknown function {x!r} (try `find`)")

    # ------------------------------------------------------------------------------ rendering
    def describe_val(self, v):
        if v is None:
            return "?"
        if isinstance(v, tuple):
            return f"sp+{v[1]}"
        st = self.string_at(v) if self.in_image(v) and v >= self.code_end else None
        if st is not None and len(st) >= 2:
            return json.dumps(st[:40])
        if v in self.funcs:
            return "&" + self.label(v)
        return f"{v:#x}" if v > 9 else str(v)

    def render_func(self, s):
        out = []
        for ins in self.func_insns(s):
            ann = ""
            if ins.kind in ("call", "jmp", "br") and ins.target is not None:
                ann = "-> " + self.label(ins.target) if (ins.kind != "br" and ins.target in self.funcs) \
                    else f"-> {ins.target:#x}"
            elif ins.kind == "icall" and ins.addr in self.icall_resolved:
                ann = "-> " + self.label(self.icall_resolved[ins.addr])
            if ins.note:
                ann = (ann + "  " if ann else "") + "; " + ins.note
            out.append(f"{ins.addr:08x}:  {ins.text:<40} {ann}".rstrip())
        return out

    def summary(self, s):
        f = self.funcs[s]
        bits = [f"{self.label(s)} @ {s:#010x}  size {f['size']}  callers {len(self.callers[s])}  "
                f"callees {len(self.callees[s])}" + ("" if s in self.reachable else "  [UNREACHABLE?]")]
        if s in self.comments and self.comments[s]:
            bits.append("  // " + self.comments[s])
        if self.data_code_refs.get(s):
            bits.append("  data refs: " + ", ".join(f"{a:#x}" for a in self.data_code_refs[s][:6]))
        if self.str_refs.get(s):
            bits.append("  strings: " + "; ".join(json.dumps(self.str_at.get(a, self.string_at(a) or "")[:50])
                                                   for a in sorted(self.str_refs[s])[:12]))
        return bits

    # ------------------------------------------------------------------------------ export
    def intents(self):
        out = []
        sa = self.resolve("start_app")
        for site, f, tgt, args, slots in self.call_sites:
            if tgt != sa:
                continue
            fields = slots.get(0) or [None] * 4
            dv = lambda v: self.describe_val(v) if v is not None else "?"  # noqa: E731
            out.append({"site": site, "func": f, "name": dv(fields[0]),
                        "action": fields[1] if isinstance(fields[1], int) else None,
                        "data": dv(fields[2]), "exdata": dv(fields[3])})
        return out

    def arg_table(self):
        rows = []
        wanted = {}
        for n, k in ARG_FUNCS.items():
            try:
                wanted[self.resolve(n)] = (n, k)
            except SystemExit:
                pass
        for site, f, tgt, args, slots in self.call_sites:
            if tgt in wanted:
                n, k = wanted[tgt]
                rows.append({"site": site, "func": f, "callee": n,
                             "args": [self.describe_val(args[i]) for i in range(k)]})
        return rows

    def to_json(self):
        funcs = []
        for s in self.starts:
            f = self.funcs[s]
            funcs.append({
                "a": s, "n": self.label(s), "sz": f["size"], "c": self.comments.get(s, ""),
                "out": sorted(self.callees[s]), "in": sorted(self.callers[s]),
                "dr": self.data_code_refs.get(s, [])[:8], "r": s in self.reachable,
                "s": [self.str_at.get(a) or self.string_at(a) or "" for a in sorted(self.str_refs.get(s, ()))][:40],
                "asm": "\n".join(self.render_func(s)),
            })
        return {
            "image": os.path.relpath(self.image_path, ROOT),
            "sha256": hashlib.sha256(self.buf).hexdigest(),
            "code_end": self.code_end,
            "funcs": funcs,
            "apps": self.apps,
            "ui": [dict(h, sty=list(h["sty"]) if h["sty"] else None) for h in self.ui_handlers],
            "intents": self.intents(),
            "args": self.arg_table(),
            "keys": fw_symbols.KEYS,
        }


# --------------------------------------------------------------------------------------------- caching
def load(image):
    sha = hashlib.sha256(open(image, "rb").read() + open(os.path.join(HERE, "fw_symbols.py"), "rb").read()
                         + open(__file__, "rb").read()).hexdigest()[:16]
    cache = os.path.join(OUT_DIR, f"cache_{sha}.pickle")
    if os.path.exists(cache):
        try:
            return pickle.load(open(cache, "rb"))
        except Exception:
            pass
    m = FwMap(image)
    m._bisect = None
    os.makedirs(OUT_DIR, exist_ok=True)
    for old in os.listdir(OUT_DIR):
        if old.startswith("cache_") and old.endswith(".pickle"):
            os.remove(os.path.join(OUT_DIR, old))
    pickle.dump(m, open(cache, "wb"))
    import bisect
    m._bisect = bisect
    return m


def _fix(m):
    if m._bisect is None:
        import bisect
        m._bisect = bisect
    return m


# --------------------------------------------------------------------------------------------- commands
def cmd_build(m, a):
    data = m.to_json()
    path = os.path.join(OUT_DIR, "fwmap.json")
    json.dump(data, open(path, "w"))
    tpl = open(os.path.join(HERE, "fwmap_explorer.html")).read()
    html = tpl.replace("/*__FWMAP_DATA__*/null", json.dumps(data).replace("</", "<\\/"))
    open(os.path.join(OUT_DIR, "index.html"), "w").write(html)
    n_un = sum(1 for s in m.starts if s not in m.reachable)
    print(f"{len(m.starts)} functions ({n_un} unreachable candidates), code ends {m.code_end:#x}, "
          f"{len(m.apps)} apps, {len(m.ui_handlers)} UI handlers, {len(data['intents'])} start_app sites")
    print(f"wrote {os.path.relpath(path, ROOT)} and {os.path.relpath(os.path.join(OUT_DIR, 'index.html'), ROOT)}")


def cmd_func(m, a):
    s = m.resolve(a.name)
    print("\n".join(m.summary(s)))
    print("  callers: " + ", ".join(m.label(c) for c in sorted(m.callers[s])))
    print("  callees: " + ", ".join(m.label(c) for c in sorted(m.callees[s])))
    print()
    print("\n".join(m.render_func(s)[: a.max]))


def cmd_callers(m, a):
    s = m.resolve(a.name)
    for site in sorted(m.sites_to[s]):
        print(f"  {site:#010x}  in {m.label(m.func_of(site))}")
    for d in m.data_code_refs.get(s, []):
        print(f"  {d:#010x}  (data pointer)")
    for d in m.imm_code_refs.get(s, []):
        print(f"  {d:#010x}  (address loaded in {m.label(m.func_of(d))})")


def cmd_callees(m, a):
    s = m.resolve(a.name)
    for site, f, tgt, args, slots in m.call_sites:
        if f == s and tgt is not None:
            argtxt = ", ".join(m.describe_val(args[k]) for k in range(4) if args[k] is not None)
            print(f"  {site:#010x}  {m.label(tgt)}({argtxt})")


def cmd_tree(m, a):
    s = m.resolve(a.name)
    edges = m.callers if a.up else m.callees
    seen = set()

    def walk(f, d, prefix):
        mark = " (see above)" if f in seen else ""
        print(f"{prefix}{m.label(f)} {f:#x}{mark}")
        if f in seen or d >= a.depth:
            return
        seen.add(f)
        for c in sorted(edges[f], key=m.label):
            walk(c, d + 1, prefix + "  ")
    walk(s, 0, "")


def cmd_path(m, a):
    src, dst = m.resolve(a.src), m.resolve(a.dst)
    prev = {src: None}
    q = collections.deque([src])
    while q:
        f = q.popleft()
        if f == dst:
            break
        for c in m.callees[f]:
            if c not in prev:
                prev[c] = f
                q.append(c)
    if dst not in prev:
        print("no static call path (may go through an event/timer/table indirection)")
        return
    chain = []
    f = dst
    while f is not None:
        chain.append(f)
        f = prev[f]
    print(" -> ".join(m.label(f) for f in reversed(chain)))


def cmd_apps(m, a):
    for app in m.apps:
        print(f"{app['name']:<16} entry {app['entry']:#x}  ops {app['ops']:#x}  "
              f"state_machine {m.label(app['state_machine'])}  event_handler {m.label(app['event_handler'])}")


def cmd_ui(m, a):
    for h in m.ui_handlers:
        sty = h["sty"]
        where = f"{sty[0]} type {sty[1]:#x} @ {sty[2]:#x}" if sty else "-"
        fs = "  ".join(f"{k}={m.label(h[k])}" for k in ("ontouch", "onkey", "onchange") if h[k])
        print(f"{h['id']:#010x}  [{where}]  {fs}")


def cmd_intents(m, a):
    for it in m.intents():
        act = f"{it['action']:#x}" if it["action"] is not None else "?"
        print(f"{it['site']:#010x} in {m.label(it['func']):<34} start_app({{{it['name']}, {act}, {it['data']}, {it['exdata']}}})")


def cmd_args(m, a):
    for r in m.arg_table():
        if a.callee and r["callee"] != a.callee:
            continue
        print(f"{r['site']:#010x} in {m.label(r['func']):<34} {r['callee']}({', '.join(r['args'])})")


def cmd_dead(m, a):
    runs = []
    for s in m.starts:
        if s in m.reachable or s in m.imm_code_refs or s in m.data_code_refs:
            continue
        runs.append((s, m.funcs[s]["end"]))
    merged = []
    for s, e in runs:
        if merged and merged[-1][1] == s:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    merged.sort(key=lambda r: r[1] - r[0], reverse=True)
    total = sum(e - s for s, e in merged)
    print(f"{len(runs)} unreferenced functions, {total} bytes in {len(merged)} runs (largest first).")
    print("Unreferenced statically != dead: check for computed pointers before reusing any of this.")
    for s, e in merged[: a.n]:
        strs = set()
        f = s
        while f is not None and f < e:
            strs |= {m.str_at.get(x, "")[:40] for x in m.str_refs.get(f, ())}
            nxt = [x for x in m.starts if x > f][:1]
            f = nxt[0] if nxt else None
        print(f"  {s:#010x}..{e:#010x}  {e - s:6d} B  {m.label(s)}  {'; '.join(sorted(strs))[:110]}")


def cmd_find(m, a):
    rx = re.compile(a.regex, re.I)
    for s in m.starts:
        if rx.search(m.label(s)):
            print(f"  func  {s:#010x}  {m.label(s)}")
    for addr, t in m.str_at.items():
        if addr >= m.code_end and rx.search(t):
            users = [m.label(f) for f, ss in m.str_refs.items() if addr in ss]
            print(f"  str   {addr:#010x}  {json.dumps(t[:70])}  <- {', '.join(users[:6]) or '(no code ref found)'}")


def cmd_syms(m, a):
    lines = ["/* GENERATED by tools/jl_fwmap.py syms from tools/fw_symbols.py - do not edit by hand. */",
             "/* SUVCON JieLi DV17 (AC57xx) app image N3J6-20240904, loaded at 0x04000000. */", ""]
    for addr, (name, comment) in sorted(fw_symbols.FUNCS.items()):
        if name.endswith("?"):
            continue
        lines.append(f"PROVIDE({name:<32} = {addr:#010x});" + (f"  /* {comment} */" if comment else ""))
    lines.append("")
    for addr, (name, ctype, comment) in sorted(fw_symbols.DATA.items()):
        lines.append(f"PROVIDE({name:<32} = {addr:#010x});  /* {ctype}: {comment} */")
    lines.append("")
    for addr, name in sorted(fw_symbols.STRINGS.items()):
        txt = m.str_at.get(addr)
        assert txt is not None, f"{name} @ {addr:#x} is not the start of a string"
        lines.append(f"PROVIDE({name:<32} = {addr:#010x});  /* {json.dumps(txt)} */")
    path = os.path.join(ROOT, "c_patches/dv17_syms.ld")
    open(path, "w").write("\n".join(lines) + "\n")
    print(f"wrote {os.path.relpath(path, ROOT)}")
    # C API for mods: absolute function pointers, so mod code can sit anywhere in RAM
    by_name = {n: a for a, (n, _) in fw_symbols.FUNCS.items()}
    h = ["/* GENERATED by tools/jl_fwmap.py syms from tools/fw_symbols.py - do not edit by hand. */",
         "/* Included by dv17_mod.h. Firmware functions are called through absolute pointers. */",
         "#ifndef DV17_API_H", "#define DV17_API_H", "", "struct intent;", "struct sys_event;", ""]
    for name, proto in fw_symbols.PROTOS.items():
        mm = re.match(r"^(.*?)\b" + re.escape(name) + r"\((.*)\)$", proto)
        assert mm and name in by_name, f"bad prototype or unknown function: {proto}"
        ret, args = mm.group(1).strip(), mm.group(2)
        cmt = fw_symbols.FUNCS[by_name[name]][1]
        h.append(f"/* {proto}" + (f"  -- {cmt}" if cmt else "") + " */")
        h.append(f"#define {name} (({ret} (*)({args}))0x{by_name[name]:08x}u)")
    h.append("")
    ctypes_ok = {"uint32_t": "uint32_t", "uint8_t": "uint8_t"}
    for addr, (name, ctype, comment) in sorted(fw_symbols.DATA.items()):
        if ctype in ctypes_ok:
            h.append(f"#define {name} (*(volatile {ctype} *)0x{addr:08x}u)  /* {comment} */")
        else:
            h.append(f"#define {name} ((void *)0x{addr:08x}u)  /* {ctype}: {comment} */")
    h.append("")
    for addr, name in sorted(fw_symbols.STRINGS.items()):
        h.append(f"#define {name} ((const char *)0x{addr:08x}u)  /* {json.dumps(m.str_at[addr])} */")
    h += ["", "#endif", ""]
    path = os.path.join(ROOT, "c_patches/dv17_api.h")
    open(path, "w").write("\n".join(h))
    print(f"wrote {os.path.relpath(path, ROOT)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--image", default=DEFAULT_IMAGE)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build")
    p = sub.add_parser("func"); p.add_argument("name"); p.add_argument("--max", type=int, default=600)
    p = sub.add_parser("callers"); p.add_argument("name")
    p = sub.add_parser("callees"); p.add_argument("name")
    p = sub.add_parser("tree"); p.add_argument("name"); p.add_argument("--depth", type=int, default=3)
    p.add_argument("--up", action="store_true")
    p = sub.add_parser("path"); p.add_argument("src"); p.add_argument("dst")
    sub.add_parser("apps"); sub.add_parser("ui"); sub.add_parser("intents")
    p = sub.add_parser("args"); p.add_argument("callee", nargs="?")
    p = sub.add_parser("dead"); p.add_argument("-n", type=int, default=40)
    p = sub.add_parser("find"); p.add_argument("regex")
    sub.add_parser("syms")
    a = ap.parse_args()
    m = _fix(load(a.image))
    globals()["cmd_" + a.cmd](m, a)


if __name__ == "__main__":
    main()
