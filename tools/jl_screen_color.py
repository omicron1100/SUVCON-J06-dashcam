#!/usr/bin/env python3
"""
Hardware LCD screen color tuner for the SUVCON (JieLi DV17 / AC57xx) dashcam.

The DV17 Display Mixer Module (IMD/DMM @ 0x3f9b800..0x3f9b86c) applies an 816-byte
`struct color_correct` (`res.res/scr_scene_1..5.bin`) to every frame sent to the LCD
(boot animation, UI menus, live camera preview, and playback):

  +0x00..+0x05  u16  y_gain, u_gain, v_gain      (Q8: 256 = 1.00x; stock: 294, 327, 286)
  +0x06..+0x0b  s16  y_offs, u_offs, v_offs      (signed;          stock:  +8,   0,   0)
  +0x0c..+0x11  u16  r_gain, g_gain, b_gain      (Q7: 128 = 1.00x; stock: 143, 160, 166)
  +0x12..+0x17  s16  r_offs, g_offs, b_offs      (signed;          stock:   0,   0,   0)
  +0x18..+0x29  3x3  CCM r/g/b_coe0..2           (Q7: 128 = 1.00x; stock: identity)
  +0x2a..+0x2f  u16  r_gma_val, g_gma_val, b_gma_val  (gamma * 100 metadata)
  +0x30..+0x32f u8[3][256] r_gma, g_gma, b_gma   (per-channel hardware gamma LUTs)

Why stock colors look cool/blue-shifted and washed out:
  Stock `scr_scene_*.bin` boosts blue chroma (`u_gain=327 = 1.28x`) and blue/green RGB gains
  (`g_gain=160 = 1.25x`, `b_gain=166 = 1.30x`) far above red (`v_gain=1.12x`, `r_gain=1.12x`),
  while stacking `y_gain=1.15x` + `y_offs=+8` on top — pushing purples toward dark blue and
  clipping light grays/magentas to white.

Modes:
  1. Offline inspect:
       python3 tools/jl_screen_color.py --inspect work/unpacked/res_res/scr_scene_1.bin
       python3 tools/jl_screen_color.py --inspect work/mod/final/flash.bin

  2. Live RAM tuning over USB (zero flash writes; power cycle restores flash):
       sudo python3 tools/jl_screen_color.py --live --preset neutral
       sudo python3 tools/jl_screen_color.py --web --port 8766

  3. Bake into a flashable 2 MiB image (modifies ONLY scr_scene_1..5.bin inside res.res):
       python3 tools/jl_screen_color.py --preset neutral \\
         --base-flash work/mod/final/flash.bin \\
         --out-flash  work/mod/final/flash_neutral_scr.bin
       sudo python3 -I tools/jl_flash_res.py --image work/mod/final/flash_neutral_scr.bin
       sudo python3 -I tools/jl_flash_res.py --image work/mod/final/flash_neutral_scr.bin --write
"""
import argparse
import ctypes
import fcntl
import hashlib
import http.server
import json
import math
import os
import socketserver
import struct
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_flash_backup as fb  # noqa: E402
import jl_ram_probe as rp     # noqa: E402
import jl_repack              # noqa: E402
import jl_res_patch           # noqa: E402
import jl_unpack              # noqa: E402

STRUCT_SIZE = 0x330  # 816 bytes
HDR_FMT = "<HHHhhhHHHhhhHhhhHhhhHHHH"
assert struct.calcsize(HDR_FMT) == 0x30

# Live firmware IMD color state (verified in sdram_04000000.bin @ 0x0406cd64, 0x0406d070, 0x0406d468):
IMD_COLOR_PTR_ADDR = 0x044290CC    # [0x04428cd0 + 1020]: pointer to active 816-byte struct color_correct
IMD_COLOR_DIRTY_ADDR = 0x044290D0  # [0x04428cd0 + 1024]: dirty bitmask (0x01fffffe reloads all regs + 3 LUTs on next VSYNC)
IMD_DIRTY_ALL = 0x01FFFFFE
IMD_DEV_DEFAULT_ADDR = 0x040C4E68  # hardware identity struct color_correct inside struct imd_dev

RES_START = 0x08F000
RES_END = 0x109000
SECTOR = 0x1000

SG_DXFER_TO_DEV = -2
ALLOWED_VENDOR_CMDS = {
    0xFC0A: "GET_ONLINE_DEVICE",
    0xFC14: "GET_USB_BUFFER_SIZE",
    0xFD07: "READ_MEMORY",
    0xFB06: "WRITE_MEMORY",
}

PRESETS = {
    "stock": {
        "desc": "Factory SUVCON scr_scene_*.bin (cool blue-green boost + lifted/clipped highlights)",
        "y_gain": 294, "u_gain": 327, "v_gain": 286,
        "y_offs": 8,   "u_offs": 0,   "v_offs": 0,
        "r_gain": 143, "g_gain": 160, "b_gain": 166,
        "r_offs": 0,   "g_offs": 0,   "b_offs": 0,
        "ccm": [128, 0, 0, 0, 128, 0, 0, 0, 128],
        "r_gamma": 1.0, "g_gamma": 1.0, "b_gamma": 1.0,
    },
    "neutral": {
        "desc": "Exact DV17 hardware identity (1.00x Y/U/V & R/G/B, 0 offset, linear gamma)",
        "y_gain": 256, "u_gain": 256, "v_gain": 256,
        "y_offs": 0,   "u_offs": 0,   "v_offs": 0,
        "r_gain": 128, "g_gain": 128, "b_gain": 128,
        "r_offs": 0,   "g_offs": 0,   "b_offs": 0,
        "ccm": [128, 0, 0, 0, 128, 0, 0, 0, 128],
        "r_gamma": 1.0, "g_gamma": 1.0, "b_gamma": 1.0,
    },
    "warm-vivid": {
        "desc": "Neutral-warm balance with slightly richer midtones/red-magenta & unclipped whites",
        "y_gain": 256, "u_gain": 256, "v_gain": 272,
        "y_offs": 0,   "u_offs": 0,   "v_offs": 0,
        "r_gain": 136, "g_gain": 128, "b_gain": 120,
        "r_offs": 0,   "g_offs": 0,   "b_offs": 0,
        "ccm": [128, 0, 0, 0, 128, 0, 0, 0, 128],
        "r_gamma": 1.15, "g_gamma": 1.15, "b_gamma": 1.15,
    },
    "deep-gamma": {
        "desc": "Identity white balance with gamma 1.25 curve to counter washed-out TN/IPS backlight",
        "y_gain": 256, "u_gain": 256, "v_gain": 256,
        "y_offs": 0,   "u_offs": 0,   "v_offs": 0,
        "r_gain": 128, "g_gain": 128, "b_gain": 128,
        "r_offs": 0,   "g_offs": 0,   "b_offs": 0,
        "ccm": [128, 0, 0, 0, 128, 0, 0, 0, 128],
        "r_gamma": 1.25, "g_gamma": 1.25, "b_gamma": 1.25,
    },
}


def make_gamma_lut(gamma: float) -> bytes:
    """Build 256-byte LUT: out = round(255 * (i/255)^gamma). gamma > 1 deepens midtones; < 1 lifts."""
    g = max(0.2, min(4.0, float(gamma)))
    if abs(g - 1.0) < 1e-6:
        return bytes(range(256))
    return bytes(max(0, min(255, int(round(255.0 * ((i / 255.0) ** g))))) for i in range(256))


def estimate_gamma(lut: bytes) -> float:
    """Estimate effective gamma exponent from mid-point of a 256-byte LUT."""
    if lut == bytes(range(256)):
        return 1.0
    v = lut[128]
    if v <= 0 or v >= 255:
        return 1.0
    return round(math.log(v / 255.0) / math.log(128.0 / 255.0), 3)


def clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(v)))


def pack_color_cfg(cfg: dict) -> bytes:
    ccm = cfg.get("ccm", [128, 0, 0, 0, 128, 0, 0, 0, 128])
    assert len(ccm) == 9, "ccm must have 9 ints"
    rg = float(cfg.get("r_gamma", 1.0))
    gg = float(cfg.get("g_gamma", 1.0))
    bg = float(cfg.get("b_gamma", 1.0))
    r_lut = cfg.get("r_lut") or make_gamma_lut(rg)
    g_lut = cfg.get("g_lut") or make_gamma_lut(gg)
    b_lut = cfg.get("b_lut") or make_gamma_lut(bg)
    assert len(r_lut) == 256 and len(g_lut) == 256 and len(b_lut) == 256

    hdr = struct.pack(
        HDR_FMT,
        clamp(cfg["y_gain"], 0, 1023),
        clamp(cfg["u_gain"], 0, 1023),
        clamp(cfg["v_gain"], 0, 1023),
        clamp(cfg["y_offs"], -255, 255),
        clamp(cfg["u_offs"], -255, 255),
        clamp(cfg["v_offs"], -255, 255),
        clamp(cfg["r_gain"], 0, 511),
        clamp(cfg["g_gain"], 0, 511),
        clamp(cfg["b_gain"], 0, 511),
        clamp(cfg["r_offs"], -255, 255),
        clamp(cfg["g_offs"], -255, 255),
        clamp(cfg["b_offs"], -255, 255),
        clamp(ccm[0], 0, 511), clamp(ccm[1], -256, 255), clamp(ccm[2], -256, 255),
        clamp(ccm[3], -256, 255), clamp(ccm[4], 0, 511), clamp(ccm[5], -256, 255),
        clamp(ccm[6], -256, 255), clamp(ccm[7], -256, 255), clamp(ccm[8], 0, 511),
        clamp(int(round(rg * 100)), 10, 400),
        clamp(int(round(gg * 100)), 10, 400),
        clamp(int(round(bg * 100)), 10, 400),
    )
    out = hdr + r_lut + g_lut + b_lut
    assert len(out) == STRUCT_SIZE
    return out


def unpack_color_cfg(blob: bytes) -> dict:
    assert len(blob) == STRUCT_SIZE, f"expected {STRUCT_SIZE}B, got {len(blob)}B"
    vals = struct.unpack_from(HDR_FMT, blob, 0)
    r_lut = blob[0x30:0x130]
    g_lut = blob[0x130:0x230]
    b_lut = blob[0x230:0x330]
    return {
        "y_gain": vals[0], "u_gain": vals[1], "v_gain": vals[2],
        "y_offs": vals[3], "u_offs": vals[4], "v_offs": vals[5],
        "r_gain": vals[6], "g_gain": vals[7], "b_gain": vals[8],
        "r_offs": vals[9], "g_offs": vals[10], "b_offs": vals[11],
        "ccm": list(vals[12:21]),
        "r_gma_meta": vals[21], "g_gma_meta": vals[22], "b_gma_meta": vals[23],
        "r_gamma": estimate_gamma(r_lut),
        "g_gamma": estimate_gamma(g_lut),
        "b_gamma": estimate_gamma(b_lut),
        "r_lut_linear": r_lut == bytes(range(256)),
        "g_lut_linear": g_lut == bytes(range(256)),
        "b_lut_linear": b_lut == bytes(range(256)),
    }


def format_color_cfg(cfg: dict, label: str = "color_correct") -> str:
    c = cfg["ccm"]
    lines = [
        f"=== {label} (816 B) ===",
        f"  YUV gain (256=1.00x): Y={cfg['y_gain']:3d} ({cfg['y_gain']/256:.3f}x)  "
        f"U(Cb)={cfg['u_gain']:3d} ({cfg['u_gain']/256:.3f}x)  "
        f"V(Cr)={cfg['v_gain']:3d} ({cfg['v_gain']/256:.3f}x)",
        f"  YUV offs (signed)   : Y={cfg['y_offs']:+4d}  U={cfg['u_offs']:+4d}  V={cfg['v_offs']:+4d}",
        f"  RGB gain (128=1.00x): R={cfg['r_gain']:3d} ({cfg['r_gain']/128:.3f}x)  "
        f"G={cfg['g_gain']:3d} ({cfg['g_gain']/128:.3f}x)  "
        f"B={cfg['b_gain']:3d} ({cfg['b_gain']/128:.3f}x)",
        f"  RGB offs (signed)   : R={cfg['r_offs']:+4d}  G={cfg['g_offs']:+4d}  B={cfg['b_offs']:+4d}",
        f"  CCM (128=1.00x)     : [{c[0]:3d},{c[1]:+4d},{c[2]:+4d} | {c[3]:+4d},{c[4]:3d},{c[5]:+4d} | {c[6]:+4d},{c[7]:+4d},{c[8]:3d}]",
        f"  Gamma LUTs          : R={cfg['r_gamma']:.2f}  G={cfg['g_gamma']:.2f}  B={cfg['b_gamma']:.2f}",
    ]
    return "\n".join(lines)


class SafeColorRamScsi:
    """SG_IO wrapper strictly locked to reading SDRAM and writing ONLY the active IMD color_correct struct + dirty flag."""

    def __init__(self, path: str):
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.color_buf_ptr: int | None = None

    def close(self):
        os.close(self.fd)

    @staticmethod
    def build_vendor_cdb(cmd16: int, args: bytes) -> bytes:
        if cmd16 not in ALLOWED_VENDOR_CMDS:
            raise PermissionError(f"vendor command 0x{cmd16:04X} is BLOCKED")
        if len(args) > 14:
            raise ValueError("too many argument bytes")
        cdb = cmd16.to_bytes(2, "big") + args
        return cdb + b"\xff" * (16 - len(cdb))

    def _sg_io(self, direction: int, cdb: bytes, data: bytes | None, length: int, timeout_ms: int = 5000) -> bytes:
        cdb_buf = ctypes.create_string_buffer(cdb, len(cdb))
        if direction == SG_DXFER_TO_DEV:
            assert data is not None and len(data) == length
            data_buf = ctypes.create_string_buffer(data, length)
        else:
            data_buf = ctypes.create_string_buffer(length)
        sense = ctypes.create_string_buffer(32)
        h = fb.SgIoHdr()
        h.interface_id = ord("S")
        h.dxfer_direction = direction
        h.cmd_len = len(cdb)
        h.mx_sb_len = len(sense)
        h.dxfer_len = length
        h.dxferp = ctypes.addressof(data_buf)
        h.cmdp = ctypes.addressof(cdb_buf)
        h.sbp = ctypes.addressof(sense)
        h.timeout = timeout_ms
        fcntl.ioctl(self.fd, fb.SG_IO, h)
        if (h.info & 1) or h.status or h.host_status or h.driver_status:
            raise fb.ScsiError(
                f"cdb={cdb.hex(' ')} status=0x{h.status:02x} host=0x{h.host_status:x} "
                f"driver=0x{h.driver_status:x} sense={sense.raw[:h.sb_len_wr].hex(' ')}"
            )
        return b"" if direction == SG_DXFER_TO_DEV else data_buf.raw[: length - h.resid]

    def inquiry(self):
        d = self._sg_io(fb.SG_DXFER_FROM_DEV, bytes([0x12, 0, 0, 0, 36, 0]), None, 36)
        return (
            d[8:16].decode("ascii", "replace").strip(),
            d[16:32].decode("ascii", "replace").strip(),
            d[32:36].decode("ascii", "replace").strip(),
        )

    def read_mem(self, addr: int, size: int) -> bytes:
        if addr < rp.SDRAM_MIN or (addr + size) > rp.SDRAM_MAX:
            raise PermissionError(f"non-SDRAM read blocked: 0x{addr:08x}")
        out = bytearray()
        cur, rem = addr, size
        while rem > 0:
            n = min(rem, rp.MAX_CHUNK)
            cdb = self.build_vendor_cdb(0xFD07, cur.to_bytes(4, "big") + n.to_bytes(2, "big"))
            out += self._sg_io(fb.SG_DXFER_FROM_DEV, cdb, None, n)
            cur += n
            rem -= n
        return bytes(out)

    def _write_allowed(self, addr: int, payload: bytes):
        allowed = (
            (addr == IMD_COLOR_DIRTY_ADDR and len(payload) == 4)
            or (self.color_buf_ptr is not None and addr == self.color_buf_ptr and len(payload) == STRUCT_SIZE)
        )
        if not allowed:
            raise PermissionError(f"refusing unapproved SDRAM write 0x{addr:08x} ({len(payload)}B)")
        cur, off = addr, 0
        while off < len(payload):
            chunk = payload[off : off + rp.MAX_CHUNK]
            cdb = self.build_vendor_cdb(0xFB06, cur.to_bytes(4, "big") + len(chunk).to_bytes(2, "big"))
            self._sg_io(SG_DXFER_TO_DEV, cdb, chunk, len(chunk))
            cur += len(chunk)
            off += len(chunk)

    def discover_color_buf(self) -> int:
        ptr = struct.unpack("<I", self.read_mem(IMD_COLOR_PTR_ADDR, 4))[0]
        if not (rp.SDRAM_MIN <= ptr <= rp.SDRAM_MAX - STRUCT_SIZE):
            raise RuntimeError(f"unexpected IMD color_correct ptr 0x{ptr:08x} at 0x{IMD_COLOR_PTR_ADDR:08x}")
        self.color_buf_ptr = ptr
        return ptr

    def read_live_color_cfg(self) -> tuple[int, bytes]:
        ptr = self.discover_color_buf()
        return ptr, self.read_mem(ptr, STRUCT_SIZE)

    def apply_live_color_cfg(self, blob: bytes) -> int:
        assert len(blob) == STRUCT_SIZE
        ptr = self.discover_color_buf()
        self._write_allowed(ptr, blob)
        # Evict D-cache lines (64 KiB read sweep) so VSYNC ISR sees updated struct even across cores
        _ = self.read_mem(0x040A0000, 65536)
        self._write_allowed(IMD_COLOR_DIRTY_ADDR, struct.pack("<I", IMD_DIRTY_ALL))
        return ptr


def patch_flash_res_scenes(base_flash: str, unpacked_dir: str, blob: bytes, out_flash: str, scenes=(1, 2, 3, 4, 5)):
    """Replace scr_scene_1..5.bin inside res.res of base_flash while preserving all other res.res members (e.g. custom str.res)."""
    assert len(blob) == STRUCT_SIZE
    base = open(base_flash, "rb").read()
    assert len(base) == 0x200000, f"expected 2 MiB flash image, got {len(base)}"

    manifest = json.load(open(os.path.join(unpacked_dir, "manifest.json")))
    fres = next(f for f in manifest["files"] if f["name"] == "res.res")
    off, size, target_crc = fres["offset"], fres["size"], fres["data_crc"]
    assert off == RES_START and off + size <= RES_END
    entries = list(fres["respack"]["files"])

    with tempfile.TemporaryDirectory() as td:
        cur = jl_unpack.unpack_respack(base[off : off + size])
        assert cur["header_crc_ok"] and cur["list_crc_ok"], "base res.res header/list CRC invalid"
        for e in cur["entries"]:
            assert e["data_crc_ok"], f"base res.res entry {e['name']} CRC invalid"
            open(os.path.join(td, e["name"]), "wb").write(e["data"])

        for n in scenes:
            fname = f"scr_scene_{n}.bin"
            assert os.path.exists(os.path.join(td, fname)), f"{fname} missing in res.res"
            open(os.path.join(td, fname), "wb").write(blob)

        rebuilt, _ = jl_repack.pack_respack(td, entries)

    fixed = jl_res_patch.force_crc16(rebuilt, size, target_crc)
    img = bytearray(base)
    img[off : off + size] = fixed
    img = bytes(img)

    assert img[:off] == base[:off] and img[off + size :] == base[off + size :]
    changed = [s for s in range(0, len(img), SECTOR) if img[s : s + SECTOR] != base[s : s + SECTOR]]
    assert all(RES_START <= s < RES_END for s in changed), f"unexpected changed sectors: {[hex(s) for s in changed]}"
    jl_repack.verify_image(img)

    os.makedirs(os.path.dirname(os.path.abspath(out_flash)), exist_ok=True)
    open(out_flash, "wb").write(img)
    return changed, hashlib.sha256(img).hexdigest()


def build_cfg_from_args(a) -> dict:
    cfg = json.loads(json.dumps(PRESETS[a.preset]))
    if a.y_gain is not None: cfg["y_gain"] = a.y_gain
    if a.u_gain is not None: cfg["u_gain"] = a.u_gain
    if a.v_gain is not None: cfg["v_gain"] = a.v_gain
    if a.y_offs is not None: cfg["y_offs"] = a.y_offs
    if a.u_offs is not None: cfg["u_offs"] = a.u_offs
    if a.v_offs is not None: cfg["v_offs"] = a.v_offs
    if a.r_gain is not None: cfg["r_gain"] = a.r_gain
    if a.g_gain is not None: cfg["g_gain"] = a.g_gain
    if a.b_gain is not None: cfg["b_gain"] = a.b_gain
    if a.r_offs is not None: cfg["r_offs"] = a.r_offs
    if a.g_offs is not None: cfg["g_offs"] = a.g_offs
    if a.b_offs is not None: cfg["b_offs"] = a.b_offs
    if a.gamma is not None:
        cfg["r_gamma"] = cfg["g_gamma"] = cfg["b_gamma"] = a.gamma
    if a.r_gamma is not None: cfg["r_gamma"] = a.r_gamma
    if a.g_gamma is not None: cfg["g_gamma"] = a.g_gamma
    if a.b_gamma is not None: cfg["b_gamma"] = a.b_gamma
    if a.ccm is not None:
        vals = [int(x.strip()) for x in a.ccm.split(",")]
        if len(vals) != 9:
            raise SystemExit("--ccm requires 9 comma-separated integers (e.g. 128,0,0,0,128,0,0,0,128)")
        cfg["ccm"] = vals
    return cfg


def cli_command_for_cfg(cfg: dict) -> str:
    parts = [
        "python3 tools/jl_screen_color.py --preset neutral",
        f"--y-gain {cfg['y_gain']} --u-gain {cfg['u_gain']} --v-gain {cfg['v_gain']}",
        f"--y-offs {cfg['y_offs']} --u-offs {cfg['u_offs']} --v-offs {cfg['v_offs']}",
        f"--r-gain {cfg['r_gain']} --g-gain {cfg['g_gain']} --b-gain {cfg['b_gain']}",
        f"--r-offs {cfg['r_offs']} --g-offs {cfg['g_offs']} --b-offs {cfg['b_offs']}",
        f"--r-gamma {cfg['r_gamma']:.2f} --g-gamma {cfg['g_gamma']:.2f} --b-gamma {cfg['b_gamma']:.2f}",
    ]
    if cfg.get("ccm") != [128, 0, 0, 0, 128, 0, 0, 0, 128]:
        parts.append("--ccm " + ",".join(str(x) for x in cfg["ccm"]))
    parts += [
        "--base-flash work/mod/final/flash.bin",
        "--out-flash work/mod/final/flash_custom_tuned_scr.bin",
    ]
    return " \\\n  ".join(parts)


WEB_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>SUVCON Dashcam Live Screen Color Tuner</title>
<style>
  body { font-family: system-ui, sans-serif; background:#14161a; color:#e6e8ec; margin:0; padding:20px; }
  h1 { margin:0 0 6px; font-size:20px; }
  .sub { color:#9aa3b2; font-size:13px; margin-bottom:16px; }
  .row { display:flex; gap:16px; flex-wrap:wrap; align-items:flex-start; }
  .card { background:#1d2128; border:1px solid #2d3340; border-radius:10px; padding:14px 16px; min-width:300px; flex:1; }
  .card h2 { margin:0 0 10px; font-size:15px; color:#b8c4d9; }
  .presets { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:14px; }
  button { background:#2a3242; color:#eef2f8; border:1px solid #3f4b63; border-radius:6px; padding:7px 12px; cursor:pointer; font-size:13px; }
  button:hover { background:#384459; }
  .ctrl { display:grid; grid-template-columns:110px 1fr 56px; align-items:center; gap:8px; margin:6px 0; font-size:13px; }
  input[type=range] { width:100%; accent-color:#6ea8fe; }
  .val { text-align:right; font-variant-numeric:tabular-nums; color:#9ec5fe; }
  pre { background:#0e1014; border:1px solid #2a303c; border-radius:8px; padding:12px; font-size:12px; overflow:auto; color:#c8e1ff; }
  #status { font-size:12px; color:#7ee787; margin-top:8px; }
</style></head><body>
<h1>SUVCON Dashcam Live Hardware Screen Color Tuner</h1>
<div class="sub">Writes directly to active DV17 IMD/DMM color_correct buffer in volatile SDRAM (zero flash writes; power-cycle restores flash).</div>
<div class="presets">
  <button onclick="loadPreset('neutral')">Neutral (1.0x Identity)</button>
  <button onclick="loadPreset('warm-vivid')">Warm &amp; Vivid</button>
  <button onclick="loadPreset('deep-gamma')">Deep Gamma (1.25)</button>
  <button onclick="loadPreset('stock')">Factory Stock</button>
  <button onclick="refreshLive()">Reload from Camera</button>
</div>
<div class="row">
  <div class="card">
    <h2>YUV Stage (256 = 1.00x)</h2>
    <div id="yuv-ctrls"></div>
  </div>
  <div class="card">
    <h2>RGB Stage (128 = 1.00x)</h2>
    <div id="rgb-ctrls"></div>
  </div>
  <div class="card">
    <h2>Per-Channel Gamma LUTs</h2>
    <div id="gma-ctrls"></div>
    <svg id="curve" width="260" height="140" viewBox="0 0 260 140" style="background:#0e1014;border:1px solid #2a303c;border-radius:6px;margin-top:10px;display:block"></svg>
  </div>
</div>
<div class="card" style="margin-top:16px">
  <h2>Bake Into Permanent <code>res.res</code> Image</h2>
  <pre id="cli"></pre>
  <div id="status">Connecting...</div>
</div>
<script>
const PRESETS = __PRESETS__;
let cfg = null;
let timer = null;

const YUV_SPEC = [
  ['y_gain', 'Y Gain (Luma)', 128, 384, 1],
  ['u_gain', 'U Gain (Blue)', 128, 384, 1],
  ['v_gain', 'V Gain (Red)',  128, 384, 1],
  ['y_offs', 'Y Offset',      -48,  48, 1],
  ['u_offs', 'U Offset',      -32,  32, 1],
  ['v_offs', 'V Offset',      -32,  32, 1],
];
const RGB_SPEC = [
  ['r_gain', 'R Gain', 64, 192, 1],
  ['g_gain', 'G Gain', 64, 192, 1],
  ['b_gain', 'B Gain', 64, 192, 1],
  ['r_offs', 'R Offset', -48, 48, 1],
  ['g_offs', 'G Offset', -48, 48, 1],
  ['b_offs', 'B Offset', -48, 48, 1],
];
const GMA_SPEC = [
  ['all_gamma', 'All Gamma', 0.50, 2.20, 0.05],
  ['r_gamma',   'R Gamma',   0.50, 2.20, 0.05],
  ['g_gamma',   'G Gamma',   0.50, 2.20, 0.05],
  ['b_gamma',   'B Gamma',   0.50, 2.20, 0.05],
];

function buildGroup(id, spec) {
  const el = document.getElementById(id);
  el.innerHTML = spec.map(([k, lbl, mn, mx, st]) =>
    `<div class="ctrl"><label>${lbl}</label>` +
    `<input type="range" id="s_${k}" min="${mn}" max="${mx}" step="${st}" oninput="onSlide('${k}', this.value)">` +
    `<span class="val" id="v_${k}"></span></div>`
  ).join('');
}

function renderUI() {
  for (const [k] of [...YUV_SPEC, ...RGB_SPEC]) {
    document.getElementById('s_' + k).value = cfg[k];
    const extra = k.endsWith('_gain') ? (k.startsWith('y')||k.startsWith('u')||k.startsWith('v')
      ? ` (${(cfg[k]/256).toFixed(2)}x)` : ` (${(cfg[k]/128).toFixed(2)}x)`) : '';
    document.getElementById('v_' + k).textContent = cfg[k] + extra;
  }
  const avg = ((cfg.r_gamma + cfg.g_gamma + cfg.b_gamma) / 3).toFixed(2);
  document.getElementById('s_all_gamma').value = avg;
  document.getElementById('v_all_gamma').textContent = avg;
  for (const k of ['r_gamma', 'g_gamma', 'b_gamma']) {
    document.getElementById('s_' + k).value = cfg[k].toFixed(2);
    document.getElementById('v_' + k).textContent = cfg[k].toFixed(2);
  }
  drawCurve();
  updateCli();
}

function drawCurve() {
  const svg = document.getElementById('curve');
  const mk = (g, col) => {
    let d = '';
    for (let i = 0; i <= 32; i++) {
      const x = i / 32;
      const y = Math.pow(x, g);
      d += (i === 0 ? 'M' : 'L') + (10 + x * 240).toFixed(1) + ',' + (130 - y * 120).toFixed(1);
    }
    return `<path d="${d}" fill="none" stroke="${col}" stroke-width="2" opacity="0.85"/>`;
  };
  svg.innerHTML = `<line x1="10" y1="130" x2="250" y2="10" stroke="#333c4d" stroke-dasharray="3,3"/>` +
    mk(cfg.r_gamma, '#ff6b6b') + mk(cfg.g_gamma, '#51cf66') + mk(cfg.b_gamma, '#339af0');
}

function updateCli() {
  document.getElementById('cli').textContent =
    `python3 tools/jl_screen_color.py --preset neutral \\\n` +
    `  --y-gain ${cfg.y_gain} --u-gain ${cfg.u_gain} --v-gain ${cfg.v_gain} \\\n` +
    `  --y-offs ${cfg.y_offs} --u-offs ${cfg.u_offs} --v-offs ${cfg.v_offs} \\\n` +
    `  --r-gain ${cfg.r_gain} --g-gain ${cfg.g_gain} --b-gain ${cfg.b_gain} \\\n` +
    `  --r-offs ${cfg.r_offs} --g-offs ${cfg.g_offs} --b-offs ${cfg.b_offs} \\\n` +
    `  --r-gamma ${cfg.r_gamma.toFixed(2)} --g-gamma ${cfg.g_gamma.toFixed(2)} --b-gamma ${cfg.b_gamma.toFixed(2)} \\\n` +
    `  --base-flash work/mod/final/flash.bin \\\n` +
    `  --out-flash  work/mod/final/flash_custom_tuned_scr.bin\n\n` +
    `sudo python3 -I tools/jl_flash_res.py --image work/mod/final/flash_custom_tuned_scr.bin --write`;
}

function onSlide(k, v) {
  if (k === 'all_gamma') {
    cfg.r_gamma = cfg.g_gamma = cfg.b_gamma = parseFloat(v);
  } else if (k.endsWith('_gamma')) {
    cfg[k] = parseFloat(v);
  } else {
    cfg[k] = parseInt(v, 10);
  }
  renderUI();
  clearTimeout(timer);
  timer = setTimeout(pushLive, 40);
}

function loadPreset(name) {
  cfg = JSON.parse(JSON.stringify(PRESETS[name]));
  renderUI();
  pushLive();
}

async function pushLive() {
  const st = document.getElementById('status');
  try {
    const r = await fetch('/api/apply', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(cfg),
    });
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || r.statusText);
    st.style.color = '#7ee787';
    st.textContent = `Applied live to 0x${j.ptr.toString(16)} (${j.ms} ms)`;
  } catch (e) {
    st.style.color = '#ff7b72';
    st.textContent = 'Error: ' + e.message;
  }
}

async function refreshLive() {
  const r = await fetch('/api/current');
  const j = await r.json();
  cfg = j.cfg;
  renderUI();
  document.getElementById('status').textContent = `Loaded live buffer from 0x${j.ptr.toString(16)}`;
}

buildGroup('yuv-ctrls', YUV_SPEC);
buildGroup('rgb-ctrls', RGB_SPEC);
buildGroup('gma-ctrls', GMA_SPEC);
refreshLive();
</script></body></html>
"""


def run_web_server(dev: SafeColorRamScsi, port: int):
    lock = threading.Lock()
    page_bytes = WEB_HTML.replace("__PRESETS__", json.dumps(PRESETS)).encode("utf-8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page_bytes)))
                self.end_headers()
                self.wfile.write(page_bytes)
            elif self.path == "/api/current":
                with lock:
                    ptr, blob = dev.read_live_color_cfg()
                self._send_json(200, {"ptr": ptr, "cfg": unpack_color_cfg(blob)})
            else:
                self.send_error(404)

        def do_POST(self):
            if self.path == "/api/apply":
                import time
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                try:
                    t0 = time.monotonic()
                    blob = pack_color_cfg(body)
                    with lock:
                        ptr = dev.apply_live_color_cfg(blob)
                    ms = int(round((time.monotonic() - t0) * 1000))
                    self._send_json(200, {"ok": True, "ptr": ptr, "ms": ms})
                except Exception as e:
                    self._send_json(500, {"error": str(e)})
            else:
                self.send_error(404)

    class ReusableServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    print(f"Live screen color tuner running at http://127.0.0.1:{port}  (Ctrl-C to quit)")
    with ReusableServer(("127.0.0.1", port), Handler) as srv:
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


def self_test():
    # 1. Stock scr_scene_1.bin exact round-trip
    stock_path = "work/unpacked/res_res/scr_scene_1.bin"
    if os.path.exists(stock_path):
        stock_raw = open(stock_path, "rb").read()
        assert pack_color_cfg(PRESETS["stock"]) == stock_raw, "stock preset mismatch vs scr_scene_1.bin!"
        parsed = unpack_color_cfg(stock_raw)
        assert pack_color_cfg(parsed) == stock_raw, "unpack/pack round-trip mismatch!"

    # 2. Neutral preset matches hardware identity struct in sdram_04000000.bin @ 0x040c4e68
    sdram_path = "work/unpacked/sdram_04000000.bin"
    if os.path.exists(sdram_path):
        sdram = open(sdram_path, "rb").read()
        off = IMD_DEV_DEFAULT_ADDR - 0x04000000
        fw_id_hdr = sdram[off : off + 0x30]
        neu_hdr = pack_color_cfg(PRESETS["neutral"])[:0x30]
        assert neu_hdr == fw_id_hdr, f"neutral header mismatch vs 0x{IMD_DEV_DEFAULT_ADDR:08x}!"

    # 3. Safety rails: dangerous SCSI commands & unapproved SDRAM writes must be blocked
    for bad in (0xFB00, 0xFB01, 0xFB02, 0xFB04, 0xFB08, 0xFC0C, 0xFC12, 0xFD05):
        try:
            SafeColorRamScsi.build_vendor_cdb(bad, b"")
            raise AssertionError(f"0x{bad:04X} should have been blocked!")
        except PermissionError:
            pass
    dummy = object.__new__(SafeColorRamScsi)
    dummy.color_buf_ptr = 0x044331A8
    for bad_addr, bad_len in ((0x04000000, 4), (0x044290D0, 8), (0x044331A8, 4), (0x03F9B800, 4)):
        try:
            dummy._write_allowed(bad_addr, b"\x00" * bad_len)
            raise AssertionError(f"write 0x{bad_addr:08x} ({bad_len}B) should have been blocked!")
        except PermissionError:
            pass

    # 4. End-to-end res.res patching check on latest flash image if present
    sample_flash = "work/mod/final/flash.bin"
    if os.path.exists(sample_flash):
        with tempfile.TemporaryDirectory() as td:
            out_p = os.path.join(td, "test.bin")
            changed, _ = patch_flash_res_scenes(
                sample_flash, "work/unpacked", pack_color_cfg(PRESETS["neutral"]), out_p
            )
            assert len(changed) == 3, f"expected 3 changed sectors, got {[hex(s) for s in changed]}"

    print("SELF-TEST OK (stock/neutral binary exactness, safety rails, 3-sector res.res splice verified).")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true", help="run offline verification tests")
    ap.add_argument("--inspect", metavar="PATH", help="inspect a scr_scene_*.bin or 2 MiB flash image")
    ap.add_argument("--inspect-live", action="store_true", help="read active color_correct from live camera SDRAM")
    ap.add_argument("--preset", choices=sorted(PRESETS.keys()), default="neutral",
                    help="starting color profile preset (default: neutral)")
    ap.add_argument("--y-gain", type=int, default=None, help="YUV luma gain (256=1.00x)")
    ap.add_argument("--u-gain", type=int, default=None, help="YUV U/Cb blue-chroma gain (256=1.00x)")
    ap.add_argument("--v-gain", type=int, default=None, help="YUV V/Cr red-chroma gain (256=1.00x)")
    ap.add_argument("--y-offs", type=int, default=None, help="YUV luma brightness offset (signed)")
    ap.add_argument("--u-offs", type=int, default=None, help="YUV U offset (signed)")
    ap.add_argument("--v-offs", type=int, default=None, help="YUV V offset (signed)")
    ap.add_argument("--r-gain", type=int, default=None, help="RGB red gain (128=1.00x)")
    ap.add_argument("--g-gain", type=int, default=None, help="RGB green gain (128=1.00x)")
    ap.add_argument("--b-gain", type=int, default=None, help="RGB blue gain (128=1.00x)")
    ap.add_argument("--r-offs", type=int, default=None, help="RGB red offset (signed)")
    ap.add_argument("--g-offs", type=int, default=None, help="RGB green offset (signed)")
    ap.add_argument("--b-offs", type=int, default=None, help="RGB blue offset (signed)")
    ap.add_argument("--gamma", type=float, default=None, help="gamma exponent for all 3 channels (e.g. 1.15)")
    ap.add_argument("--r-gamma", type=float, default=None, help="red gamma exponent")
    ap.add_argument("--g-gamma", type=float, default=None, help="green gamma exponent")
    ap.add_argument("--b-gamma", type=float, default=None, help="blue gamma exponent")
    ap.add_argument("--ccm", default=None, help="9 comma-separated Q7 CCM values (default identity)")
    ap.add_argument("--live", action="store_true", help="apply profile live in camera SDRAM over USB (volatile)")
    ap.add_argument("--web", action="store_true", help="start live interactive browser slider UI over USB")
    ap.add_argument("--port", type=int, default=8766, help="port for --web UI (default 8766)")
    ap.add_argument("--out-bin", default=None, help="write raw 816-byte scr_scene .bin file")
    ap.add_argument("--base-flash", default=None, help="base 2 MiB flash image to patch res.res/scr_scene_1..5.bin")
    ap.add_argument("--out-flash", default=None, help="output 2 MiB flash image")
    ap.add_argument("--unpacked-dir", default="work/unpacked", help="unpacked stock firmware dir (default work/unpacked)")
    a = ap.parse_args()

    if a.self_test:
        self_test()
        return

    if a.inspect:
        raw = open(a.inspect, "rb").read()
        if len(raw) == STRUCT_SIZE:
            print(format_color_cfg(unpack_color_cfg(raw), a.inspect))
        elif len(raw) == 0x200000:
            manifest = json.load(open(os.path.join(a.unpacked_dir, "manifest.json")))
            fres = next(f for f in manifest["files"] if f["name"] == "res.res")
            cur = jl_unpack.unpack_respack(raw[fres["offset"] : fres["offset"] + fres["size"]])
            seen = {}
            for e in cur["entries"]:
                if e["name"].startswith("scr_scene_"):
                    seen[e["name"]] = e["data"]
            uniq = {d for d in seen.values()}
            if len(uniq) == 1:
                print(format_color_cfg(unpack_color_cfg(next(iter(uniq))),
                                       f"{a.inspect} (all {len(seen)} scr_scene files identical)"))
            else:
                for k in sorted(seen):
                    print(format_color_cfg(unpack_color_cfg(seen[k]), f"{a.inspect}:{k}"))
        else:
            raise SystemExit(f"Unrecognized file size {len(raw)} (expected 816 B or 2 MiB flash)")
        return

    if a.inspect_live or a.live or a.web:
        blk = rp.find_target_disk()
        dev = SafeColorRamScsi(blk)
        try:
            inq = dev.inquiry()
            if inq[0] != "DV17":
                raise SystemExit(f"Unexpected SCSI inquiry {inq}")
            if a.inspect_live:
                ptr, blob = dev.read_live_color_cfg()
                print(format_color_cfg(unpack_color_cfg(blob), f"LIVE SDRAM @ 0x{ptr:08x}"))
                return
            if a.web:
                run_web_server(dev, a.port)
                return
            cfg = build_cfg_from_args(a)
            blob = pack_color_cfg(cfg)
            ptr = dev.apply_live_color_cfg(blob)
            print(format_color_cfg(unpack_color_cfg(blob), f"Applied LIVE @ 0x{ptr:08x}"))
            print("\nTo bake permanently into res.res:")
            print("  " + cli_command_for_cfg(cfg))
            return
        finally:
            dev.close()

    cfg = build_cfg_from_args(a)
    blob = pack_color_cfg(cfg)
    print(format_color_cfg(unpack_color_cfg(blob), f"Profile ({a.preset})"))

    if a.out_bin:
        os.makedirs(os.path.dirname(os.path.abspath(a.out_bin)), exist_ok=True)
        open(a.out_bin, "wb").write(blob)
        print(f"Wrote {a.out_bin} ({len(blob)} B)")

    if a.base_flash or a.out_flash:
        if not (a.base_flash and a.out_flash):
            raise SystemExit("Pass both --base-flash and --out-flash to build a flashable image.")
        changed, sha = patch_flash_res_scenes(a.base_flash, a.unpacked_dir, blob, a.out_flash)
        print(f"Changed 4 KiB sectors: {len(changed)} ({', '.join(hex(s) for s in changed)}) — all inside res.res")
        print(f"Wrote {a.out_flash}  SHA-256 {sha}")
        print(f"\nFlash ONLY res.res (dry-run first, then add --write):")
        print(f"  sudo python3 -I tools/jl_flash_res.py --image {a.out_flash}")
        print(f"  sudo python3 -I tools/jl_flash_res.py --image {a.out_flash} --write")


if __name__ == "__main__":
    main()
