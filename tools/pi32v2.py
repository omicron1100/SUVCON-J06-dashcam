#!/usr/bin/env python3
"""
pi32v2.py - partial disassembler for the Jieli pi32v2 CPU core (AC57xx / DV17 etc).

Pure offline analysis helper.  Encodings are transcribed from kagaimiq's
reverse-engineering notes (jielie/cpu/pi32v2.md) and the ghidra-jieli SLEIGH
spec.  Many 32-bit opcodes are only partially understood upstream ("???"),
so anything not confidently decoded is printed as raw halfwords, prefixed "?".

Instruction length is determined by the first 16-bit word (little-endian):
    0x0000..0xDFFF -> 16-bit
    0xE000..0xFEFF -> 32-bit   (two halfwords, first one is the high part)
    0xFF00..0xFFFF -> 48-bit   (three halfwords; imm32 = hw1 | hw2 << 16)

Relative branch/call targets are relative to the address of the *next*
instruction (SLEIGH: inst_next).  This includes the 48-bit 'call imm32'
(0xFF80), which is PC-relative despite being documented as absolute.
"""
import struct

U16 = struct.Struct("<H")


def sx(v, bits):
    """sign-extend v (bits wide)"""
    m = 1 << (bits - 1)
    return (v ^ m) - m


def insn_len(hw):
    if hw < 0xE000:
        return 2
    if hw < 0xFF00:
        return 4
    return 6


def weird_imm(f12):
    """pi32v2 'WeirdIMM' 12-bit immediate encoding -> 32-bit value"""
    sel = (f12 >> 8) & 0xF
    x = f12 & 0xFF
    if sel == 0:
        return x
    if sel == 1:
        return (x << 16) | x
    if sel == 2:
        return (x << 24) | (x << 8)
    if sel == 3:
        return x * 0x01010101
    # 01000Xxxxxxx .. 11111Xxxxxxx : '1Xxxxxxx' shifted left by (31-7 - n)
    n = (f12 >> 7) & 0x1F          # 5-bit selector, 0b01000..0b11111
    v = 0x80 | (f12 & 0x7F)
    shift = 24 - (n - 0b01000)     # 01000 -> <<24 ... 11111 -> <<1
    return (v << shift) & 0xFFFFFFFF


def reglist(n):
    """register list encoding used by push/pop {.., list}"""
    if n < 4:
        lo = n
        return "r3" if lo == 3 else ("r3, r2" if lo == 2 else f"r3-r{lo}")
    if n == 4:
        return "r4"
    if n == 5:
        return "r5, r4"
    return f"r{n}-r4"


SREGS = ["reti", "rete", "retx", "rets", "sr4", "psr", "cnum", "sr7",
         "sr8", "sr9", "sr10", "icfg", "usp", "ssp", "sp", "pc"]


class Pattern:
    __slots__ = ("nbits", "mask", "value", "fields", "fmt", "kind")

    def __init__(self, bits, fmt, kind=None):
        bits = bits.replace("|", "").replace(" ", "")
        self.nbits = len(bits)
        mask = value = 0
        fields = {}
        for i, ch in enumerate(bits):
            pos = self.nbits - 1 - i
            if ch in "01":
                mask |= 1 << pos
                if ch == "1":
                    value |= 1 << pos
            elif ch == "-":
                pass
            else:
                fields.setdefault(ch.upper(), []).append(pos)
        self.mask, self.value, self.fields, self.fmt, self.kind = mask, value, fields, fmt, kind

    def match(self, word):
        if (word & self.mask) != self.value:
            return None
        out = {}
        for k, poss in self.fields.items():
            v = 0
            for p in poss:
                v = (v << 1) | ((word >> p) & 1)
            out[k] = (v, len(poss))
        return out


def _p(bits, fmt, kind=None):
    return Pattern(bits, fmt, kind)


# Field helpers inside format lambdas: f['X'] -> (value, width)
def V(f, k):
    return f[k][0]


# ---------------------------------------------------------------- 16-bit ----
P16 = [
    _p("0000000000000000", lambda f, a: "nop"),
    _p("0000000000000001", lambda f, a: "idle"),
    _p("0000000000000010", lambda f, a: "bkpt"),
    _p("0000000000000011", lambda f, a: "hbkpt"),
    _p("0000000000100000", lambda f, a: "csync"),
    _p("0000000000100001", lambda f, a: "syscall"),
    _p("00000000001---10", lambda f, a: "ssync"),
    _p("00000000001---11", lambda f, a: "btbclr"),
    _p("0000000001000000", lambda f, a: "lockclr"),
    _p("0000000001000001", lambda f, a: "lockset"),
    _p("0000000001100000", lambda f, a: "cli"),
    _p("0000000001100001", lambda f, a: "sti"),
    _p("0000000010000000", lambda f, a: "rts", "ret"),
    _p("0000000010000001", lambda f, a: "rti", "ret"),
    _p("0000000010000010", lambda f, a: "rtx", "ret"),
    _p("0000000010000011", lambda f, a: "rte", "ret"),
    _p("000000001010-Xxx", lambda f, a: f"swi {V(f,'X')}"),
    _p("000000001011Xxxx", lambda f, a: f"testset b[r{V(f,'X')}]"),
    _p("000000001100Xxxx", lambda f, a: f"call r{V(f,'X')}", "icall"),
    _p("000000001101Xxxx", lambda f, a: f"goto r{V(f,'X')}", "ijmp"),
    _p("000000001110Xxxx", lambda f, a: f"cli r{V(f,'X')}"),
    _p("000000001111Xxxx", lambda f, a: f"sti r{V(f,'X')}"),
    _p("000000010000Xxxx", lambda f, a: f"tbb r{V(f,'X')}", "ijmp"),
    _p("000000010001Xxxx", lambda f, a: f"tbh r{V(f,'X')}", "ijmp"),
    _p("000000100000Xxxx", lambda f, a: f"pfetch [r{V(f,'X')}]"),
    _p("000000100001Xxxx", lambda f, a: f"iflush [r{V(f,'X')}]"),
    _p("000000100010Xxxx", lambda f, a: f"flush [r{V(f,'X')}]"),
    _p("000000100011Xxxx", lambda f, a: f"flushinv [r{V(f,'X')}]"),
    _p("00000011YyyyXxxx", lambda f, a: f"rep {V(f,'Y')+1}w, r{V(f,'X')}"),
    _p("0000010000000000", lambda f, a: "pc = [sp++]", "ret"),
    _p("0000010000010000", lambda f, a: "[--sp] = rets"),
    _p("000001000011Nnnn", lambda f, a: f"{{rets, {reglist(V(f,'N'))}}} = [sp++]"),
    _p("000001000100Nnnn", lambda f, a: f"{{{reglist(V(f,'N'))}}} = [sp++]"),
    _p("000001000101Nnnn", lambda f, a: f"{{pc, {reglist(V(f,'N'))}}} = [sp++]", "ret"),
    _p("000001000110Nnnn", lambda f, a: f"[--sp] = {{rets, {reglist(V(f,'N'))}}}", "prologue"),
    _p("000001000111Nnnn", lambda f, a: f"[--sp] = {{{reglist(V(f,'N'))}}}"),
    _p("0000010010Ssssss", lambda f, a: f"{{sr-mask {V(f,'S'):#x}}} = [sp++]"),
    _p("0000010011Ssssss", lambda f, a: f"[--sp] = {{sr-mask {V(f,'S'):#x}}}"),
    _p("000001010Yyy0Xxx", lambda f, a: f"r{V(f,'X')} = [r{V(f,'Y')}++=4]"),
    _p("000001010Yyy1Xxx", lambda f, a: f"r{V(f,'X')} = [r{V(f,'Y')}++=-4]"),
    _p("000001011Yyy0Xxx", lambda f, a: f"[r{V(f,'Y')}++=4] = r{V(f,'X')}"),
    _p("000001011Yyy1Xxx", lambda f, a: f"[r{V(f,'Y')}++=-4] = r{V(f,'X')}"),
    _p("000001100YyySXxx", lambda f, a: f"r{V(f,'X')} = h[r{V(f,'Y')}++={-2 if V(f,'S') else 2}] (u)"),
    _p("000001101YyySXxx", lambda f, a: f"h[r{V(f,'Y')}++={-2 if V(f,'S') else 2}] = r{V(f,'X')}"),
    _p("000001110YyySXxx", lambda f, a: f"r{V(f,'X')} = b[r{V(f,'Y')}++={-1 if V(f,'S') else 1}] (u)"),
    _p("000001111YyySXxx", lambda f, a: f"b[r{V(f,'Y')}++={-1 if V(f,'S') else 1}] = r{V(f,'X')}"),
    _p("000010ZzzYyy0Xxx", lambda f, a: f"r{V(f,'X')} = [r{V(f,'Y')}++=r{8+V(f,'Z')}]"),
    _p("000010ZzzYyy1Xxx", lambda f, a: f"[r{V(f,'Y')}++=r{8+V(f,'Z')}] = r{V(f,'X')}"),
    _p("000011ZzzYyy0Xxx", lambda f, a: f"r{V(f,'X')} = h[r{V(f,'Y')}++=r{8+V(f,'Z')}] (u)"),
    _p("000011ZzzYyy1Xxx", lambda f, a: f"h[r{V(f,'Y')}++=r{8+V(f,'Z')}] = r{V(f,'X')}"),
    _p("000100ZzzYyy0Xxx", lambda f, a: f"r{V(f,'X')} = b[r{V(f,'Y')}++=r{8+V(f,'Z')}] (u)"),
    _p("000100ZzzYyy1Xxx", lambda f, a: f"b[r{V(f,'Y')}++=r{8+V(f,'Z')}] = r{V(f,'X')}"),
]

# 0x1400..0x1FFF block; mirrored at 0xD400..0xDFFF with a trailing '#'
_ALU16 = [
    ("010000000000", lambda f, a: "cc = 0"),
    ("010000000001", lambda f, a: "cc = 1"),
    ("010001000000", lambda f, a: "sp = usp"),
    ("010001000001", lambda f, a: "sp = ssp"),
    ("010001000010", lambda f, a: "usp = sp"),
    ("010001000011", lambda f, a: "ssp = sp"),
    ("01001000Xxx0", lambda f, a: f"r{2*V(f,'X')+1}_r{2*V(f,'X')} = 0"),
    ("010011000Xxx", lambda f, a: f"r{8+V(f,'X')} = 0"),
    ("0101Yyy0Xxx0", lambda f, a: f"r{2*V(f,'X')+1}_r{2*V(f,'X')} = r{2*V(f,'Y')+1}_r{2*V(f,'Y')}"),
    ("0110YyyyXxxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')}"),
    ("01110Yyy0Xxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')}.b0 (u)"),
    ("01110Yyy1Xxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')}.b0 (s)"),
    ("01111Yyy0Xxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')}.l (u)"),
    ("01111Yyy1Xxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')}.l (s)"),
    ("1000YyyyXxxx", lambda f, a: f"r{V(f,'X')} += r{V(f,'Y')}"),
    ("10010Yyy0Xxx", lambda f, a: f"r{V(f,'X')} |= r{V(f,'Y')}"),
    ("10010Yyy1Xxx", lambda f, a: f"r{V(f,'X')} ^= r{V(f,'Y')}"),
    ("10011Yyy0Xxx", lambda f, a: f"r{V(f,'X')} = ~r{V(f,'Y')}"),
    ("10011Yyy1Xxx", lambda f, a: f"r{V(f,'X')} &= r{V(f,'Y')}"),
    ("10100Yyy0Xxx", lambda f, a: f"r{V(f,'X')} <<= r{V(f,'Y')}"),
    ("10100Yyy1Xxx", lambda f, a: f"r{V(f,'X')} <<<= r{V(f,'Y')}"),
    ("10101Yyy0Xxx", lambda f, a: f"r{V(f,'X')} >>= r{V(f,'Y')}"),
    ("10101Yyy1Xxx", lambda f, a: f"r{V(f,'X')} >>>= r{V(f,'Y')}"),
    ("1011YyyyXxxx", lambda f, a: f"r{V(f,'X')} *= r{V(f,'Y')}"),
    ("110ZzYyyAXxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} + r{(V(f,'Z')<<1)|V(f,'A')}"),
    ("111ZzYyyAXxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} - r{(V(f,'Z')<<1)|V(f,'A')}"),
]
for _bits, _fmt in _ALU16:
    P16.append(_p("0001" + _bits, _fmt))
    P16.append(_p("1101" + _bits, (lambda fm: (lambda f, a: fm(f, a) + "  #"))(_fmt)))

P16 += [
    _p("001Aaaaa0000Xxxx", lambda f, a: f"r{V(f,'X')} = [sp+{V(f,'A')*4:#x}]"),
    _p("001Aaaaa00010Xxx", lambda f, a: f"r{V(f,'X')} = {sx(0x20 | V(f,'A'), 6)}"),
    _p("001Aaaaa0010Xxxx", lambda f, a: f"r{V(f,'X')} = [sp+{(0x20 | V(f,'A'))*4:#x}]"),
    _p("001Aaaaa00110Xxx", lambda f, a: f"r{V(f,'X')} |= {1 << V(f,'A'):#x}"),
    _p("001Aaaaa00111Xxx", lambda f, a: f"r{V(f,'X')} ^= {1 << V(f,'A'):#x}"),
    _p("001Aaaaa01BbbXxx", lambda f, a: f"r{V(f,'X')} = {(V(f,'B') << 5) | V(f,'A'):#x}", "imm"),
    _p("001Aaaaa1000Xxxx", lambda f, a: f"[sp+{V(f,'A')*4:#x}] = r{V(f,'X')}"),
    _p("001Aaaaa1010Xxxx", lambda f, a: f"[sp+{(0x20 | V(f,'A'))*4:#x}] = r{V(f,'X')}"),
    _p("001Aaaaa10111Xxx", lambda f, a: f"r{V(f,'X')} &= ~{1 << V(f,'A'):#x}"),
    _p("001Aaaaa11BbbXxx", lambda f, a: f"r{V(f,'X')} += {sx((V(f,'B') << 5) | V(f,'A'), 8)}"),
    # 010: zero-test branches / byte load-store with small offset
    _p("010Aaaaa0Bbb0Xxx", lambda f, a: f"if (r{V(f,'X')} == 0) goto {a + 2 + sx(((V(f,'B') << 5) | V(f,'A')) << 1, 9):#x}", "jcc"),
    _p("010Aaaaa0Yyy1Xxx", lambda f, a: f"r{V(f,'X')} = b[r{V(f,'Y')}{sx(V(f,'A'),5):+d}] (u)"),
    _p("010Aaaaa1Bbb0Xxx", lambda f, a: f"if (r{V(f,'X')} != 0) goto {a + 2 + sx(((V(f,'B') << 5) | V(f,'A')) << 1, 9):#x}", "jcc"),
    _p("010Aaaaa1Yyy1Xxx", lambda f, a: f"b[r{V(f,'Y')}{sx(V(f,'A'),5):+d}] = r{V(f,'X')}"),
    # 011: word/half load-store with small offset
    _p("011Aaaaa0Yyy0Xxx", lambda f, a: f"r{V(f,'X')} = [r{V(f,'Y')}{sx(V(f,'A'),5)*4:+#x}]"),
    _p("011Aaaaa0Yyy1Xxx", lambda f, a: f"r{V(f,'X')} = h[r{V(f,'Y')}{sx(V(f,'A'),5)*2:+#x}] (u)"),
    _p("011Aaaaa1Yyy0Xxx", lambda f, a: f"[r{V(f,'Y')}{sx(V(f,'A'),5)*4:+#x}] = r{V(f,'X')}"),
    _p("011Aaaaa1Yyy1Xxx", lambda f, a: f"h[r{V(f,'Y')}{sx(V(f,'A'),5)*2:+#x}] = r{V(f,'X')}"),
    # 100: short call/goto, rep, sp adjust, small adds
    _p("100AaaaaBbbb0000", lambda f, a: f"rep {V(f,'B')+1}w x{V(f,'A')+1}"),
    _p("100Aaaaa0Bbb0001", lambda f, a: f"call {a + 2 + sx(((V(f,'B') << 5) | V(f,'A')) << 1, 9):#x}", "call"),
    _p("100AaaaaBbb00010", lambda f, a: f"sp += {sx(((V(f,'B') << 5) | V(f,'A')) << 2, 10)}"),
    _p("100AaaaaBbbb01Cc", lambda f, a: f"goto {a + 2 + sx(((V(f,'C') << 9) | (V(f,'B') << 5) | V(f,'A')) << 1, 12):#x}", "jmp"),
    _p("100Aaaaa0Yyy1Xxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} + {V(f,'A')}"),
    _p("100Aaaaa1Bb01Xxx", lambda f, a: f"r{V(f,'X')} = sp + {(V(f,'B') << 5) | V(f,'A'):#x}(?)"),
    # 101: shifts by immediate
    _p("101Aaaaa0Yyy0Xxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} << {V(f,'A') or 32}"),
    _p("101Aaaaa0Yyy1Xxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} <<< {V(f,'A') or 32}"),
    _p("101Aaaaa1Yyy0Xxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} >> {V(f,'A') or 32}"),
    _p("101Aaaaa1Yyy1Xxx", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} >>> {V(f,'A') or 32}"),
]

# ---------------------------------------------------------------- 32-bit ----
def _wimm(f):
    return weird_imm(V(f, "W"))


def _rel23(f, a):
    return a + 4 + sx((V(f, "A") << 17) | (V(f, "B") << 1), 23)


def _cmpbr(op, signed=False, simm=True):
    def fmt(f, a):
        imm = (V(f, "A") << 7) | V(f, "B")
        immv = sx(imm, 10) if simm else imm
        tgt = a + 4 + sx(V(f, "C") << 1, 10)
        return f"{'ifs' if signed else 'if'} (r{V(f,'X')} {op} {immv}) goto {tgt:#x}"
    return fmt


P32 = [
    _p("111000000000Xxxx|Aaaaaaaaaaaaaaaa", lambda f, a: f"r{V(f,'X')}.l = {V(f,'A'):#x}", "imml"),
    _p("111000000001Xxxx|Aaaaaaaaaaaaaaaa", lambda f, a: f"r{V(f,'X')}.h = {V(f,'A'):#x}", "immh"),
    _p("1110000000100000|XxxxAa00Bbbbbbbb", lambda f, a: f"r{V(f,'X')}.b{V(f,'A')} = {V(f,'B'):#x}"),
    _p("111000000100Xxxx|Aaaaaaaaaaaaaaaa", lambda f, a: f"r{V(f,'X')} = {V(f,'A'):#x}", "imm"),
    _p("1110000001100000|XxxxWwwwwwwwwwww", lambda f, a: f"r{V(f,'X')} = {_wimm(f):#x}", "imm"),
    _p("1110000001100100|XxxxYyyy00000000", lambda f, a: f"r{V(f,'X')} = {SREGS[V(f,'Y')]}"),
    _p("1110000001101000|XxxxYyyy00000000", lambda f, a: f"r{V(f,'X')}.l = r{V(f,'Y')}.l"),
    _p("1110000001110000|XxxxYyyy00000000", lambda f, a: f"r{V(f,'X')} = rev8(r{V(f,'Y')})"),
    _p("1110000001110100|XxxxYyyy00000000", lambda f, a: f"r{V(f,'X')}.l = sat8(r{V(f,'Y')}.l) (u)"),
    _p("1110000001111000|XxxxYyyy00000000", lambda f, a: f"r{V(f,'X')} = sat16(r{V(f,'Y')}) (u)"),
    _p("111000001010Xxxx|YyyyWwwwwwwwwwww", lambda f, a: f"r{V(f,'X')} = {_wimm(f):#x} - r{V(f,'Y')}"),
    _p("1110000010110000|XxxxYyyy00000000", lambda f, a: f"r{V(f,'X')} += r{V(f,'Y')} (brev)"),
    _p("1110000010110100|XxxxYyyyZzzz0000", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} + r{V(f,'Z')}"),
    _p("1110000010111000|XxxxYyyyZzzz0000", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} + r{V(f,'Z')} + c"),
    _p("111000001110Xxxx|YyyyWwwwwwwwwwww", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} + {_wimm(f):#x}", "addimm"),
    _p("111000001111Xxxx|YyyyWwwwwwwwwwww", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} - {_wimm(f):#x}"),
    _p("1110000100AaXxxx|YyyyBbbbbbbbbbbb", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} {sx((V(f,'A') << 12) | V(f,'B'), 14):+#x}", "addimm"),
    _p("111000010100Xxxx|YyyyWwwwwwwwwwww", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} | {_wimm(f):#x}"),
    _p("111000010101Xxxx|YyyyWwwwwwwwwwww", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} ^ {_wimm(f):#x}"),
    _p("111000010110Xxxx|YyyyWwwwwwwwwwww", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} & {_wimm(f):#x}"),
    _p("111000010111Xxxx|YyyyWwwwwwwwwwww", lambda f, a: f"r{V(f,'X')} = r{V(f,'Y')} & ~{_wimm(f):#x}"),
    _p("1110101010Aaaaaa|Bbbbbbbbbbbbbbbb", lambda f, a: f"call {_rel23(f, a):#x}", "call"),
    _p("1110101011Aaaaaa|Bbbbbbbbbbbbbbbb", lambda f, a: f"goto {_rel23(f, a):#x}", "jmp"),
    _p("111100000000Xxxx|Aaaaaaaaaaaaaaaa", lambda f, a: f"r{V(f,'X')}.l = {V(f,'A'):#x}  #", "imml"),
    _p("111100000001Xxxx|Aaaaaaaaaaaaaaaa", lambda f, a: f"r{V(f,'X')}.h = {V(f,'A'):#x}  #", "immh"),
    _p("111100000100Xxxx|Aaaaaaaaaaaaaaaa", lambda f, a: f"r{V(f,'X')} = {V(f,'A'):#x}  #", "imm"),
    _p("111110000AaaXxxx|BbbbbbbCcccccccc", _cmpbr("==", simm=True), "jcc"),
    _p("111110001AaaXxxx|BbbbbbbCcccccccc", _cmpbr("!=", simm=True), "jcc"),
    _p("111110010AaaXxxx|BbbbbbbCcccccccc", _cmpbr(">=", simm=False), "jcc"),
    _p("111110011AaaXxxx|BbbbbbbCcccccccc", _cmpbr("<", simm=False), "jcc"),
    _p("11111010YyyyXxxx|Cccccccccccccccc", lambda f, a: f"if ((r{V(f,'X')} & r{V(f,'Y')}) == 0) goto {a + 4 + sx(V(f,'C') << 1, 17):#x}", "jcc"),
    _p("11111011YyyyXxxx|Cccccccccccccccc", lambda f, a: f"if ((r{V(f,'X')} & r{V(f,'Y')}) != 0) goto {a + 4 + sx(V(f,'C') << 1, 17):#x}", "jcc"),
    _p("111111000AaaXxxx|BbbbbbbCcccccccc", _cmpbr(">", simm=False), "jcc"),
    _p("111111001AaaXxxx|BbbbbbbCcccccccc", _cmpbr("<=", simm=False), "jcc"),
    _p("111111010AaaXxxx|BbbbbbbCcccccccc", _cmpbr(">=", signed=True), "jcc"),
    _p("111111011AaaXxxx|BbbbbbbCcccccccc", _cmpbr("<", signed=True), "jcc"),
    _p("111111100AaaXxxx|BbbbbbbCcccccccc", _cmpbr(">", signed=True), "jcc"),
    _p("111111101AaaXxxx|BbbbbbbCcccccccc", _cmpbr("<=", signed=True), "jcc"),
]

def _sort(ps):
    ps.sort(key=lambda p: -bin(p.mask).count("1"))


_sort(P16)
_sort(P32)


class Insn:
    __slots__ = ("addr", "size", "text", "kind", "target", "imm", "reg", "raw", "val")

    def __init__(self, addr, size, text, kind=None, target=None, imm=None, reg=None, raw=b""):
        self.addr, self.size, self.text, self.kind = addr, size, text, kind
        self.target, self.imm, self.reg, self.raw = target, imm, reg, raw
        self.val = None   # value materialised in the destination register (set by analysis)

    def __repr__(self):
        return f"{self.addr:#010x}: {self.raw.hex(' '):<18} {self.text}"


def decode(buf, off, addr):
    """Decode one instruction at buf[off:], located at virtual address addr."""
    if off + 2 > len(buf):
        return None
    hw0 = U16.unpack_from(buf, off)[0]
    n = insn_len(hw0)
    if off + n > len(buf):
        return Insn(addr, 2, f"?trunc {hw0:04x}", raw=buf[off:off + 2])
    raw = bytes(buf[off:off + n])
    if n == 2:
        for p in P16:
            f = p.match(hw0)
            if f is not None:
                text = p.fmt(f, addr)
                ins = Insn(addr, 2, text, p.kind, raw=raw)
                if p.kind in ("call", "jmp", "jcc"):
                    ins.target = int(text.rsplit(" ", 1)[1], 16)
                if p.kind == "imm":
                    ins.imm = (V(f, "B") << 5) | V(f, "A")
                    ins.reg = V(f, "X")
                return ins
        return Insn(addr, 2, f"?16 {hw0:04x}", raw=raw)
    if n == 4:
        hw1 = U16.unpack_from(buf, off + 2)[0]
        word = (hw0 << 16) | hw1
        for p in P32:
            f = p.match(word)
            if f is not None:
                text = p.fmt(f, addr)
                ins = Insn(addr, 4, text, p.kind, raw=raw)
                if p.kind in ("call", "jmp", "jcc"):
                    ins.target = int(text.rsplit(" ", 1)[1], 16)
                if p.kind in ("imm", "imml", "immh"):
                    ins.reg = V(f, "X")
                    ins.imm = _wimm(f) if "W" in f else V(f, "A")
                return ins
        return Insn(addr, 4, f"?32 {hw0:04x} {hw1:04x}", raw=raw)
    hw1, hw2 = struct.unpack_from("<HH", buf, off + 2)
    imm32 = hw1 | (hw2 << 16)
    if hw0 == 0xFF80:
        # NB: upstream notes list this as 'call imm32' (absolute), but on this
        # firmware it is PC-relative: target = next_insn + imm32 (verified:
        # 1236/1323 targets land exactly on function prologues; 0 as absolute).
        tgt = (addr + 6 + imm32) & 0xFFFFFFFF
        return Insn(addr, 6, f"call {tgt:#x}", "call", target=tgt, raw=raw)
    if (hw0 & 0xFFF0) == 0xFFC0:
        return Insn(addr, 6, f"r{hw0 & 15} = {imm32:#x}", "imm", imm=imm32, reg=hw0 & 15, raw=raw)
    if (hw0 & 0xFFF0) == 0xFFE0:
        return Insn(addr, 6, f"{SREGS[hw0 & 15]} = {imm32:#x}", "srimm", imm=imm32, reg=hw0 & 15, raw=raw)
    return Insn(addr, 6, f"?48 {hw0:04x} {hw1:04x} {hw2:04x}", raw=raw)


def sweep(buf, start_off, base, end_off=None):
    """Linear-sweep disassembly generator."""
    off = start_off
    end = len(buf) if end_off is None else min(end_off, len(buf))
    while off + 2 <= end:
        ins = decode(buf, off, base + off)
        if ins is None:
            break
        yield ins
        off += ins.size
