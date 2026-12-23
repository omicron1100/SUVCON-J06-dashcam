#!/usr/bin/env python3
"""
Build a custom looping-circle boot animation (boot.mov) + updated audlogo.res
for the SUVCON (JieLi DV17 / AC57xx) dash cam.

How the stock firmware plays boot.mov (decoded from 0x040139a4 & 0x04013774):
  * On boot, ID_WINDOW_POWER_ON calls boot_onchange (0x040139a4), which tries
    fopen("mnt/spiflash/audlogo/boot.mov", "r") BEFORE falling back to the
    static JPEG in ani.pic.
  * When boot.mov exists, hardware video_dec_server plays it full-screen on fb1
    (432x240) and hides the static JPEG (0x04e049d5). Once boot.mov finishes,
    boot_mov_event_cb (0x04013978) posts boot_sem and boot continues cleanly.
  * Because JieLi's mov_unpkg (0x0403e1e6..0x0403e4f4) reads hardcoded atom
    offsets inside moov and expects single-slice H.264 Baseline AVCC frames
    (no SEI/AUD NALUs), this tool muxes the ffmpeg H.264 output into the EXACT
    JieLi mov_pkg layout and simulates mov_unpkg's parser to verify every field.
  * Page 0 of ani.pic (the old 26.8 KB stock boot JPEG) is replaced with a tiny
    black 432x240 fallback JPEG (keeping Page 1 shutdown logo intact), freeing
    ~25 KB inside audlogo.res so boot.mov fits alongside all 13 stock .adp clips.
  * audlogo.res is padded to exact stock size (252,121 B) with 2 CRC16-forcing
    tail bytes so Sector 0, uboot.boot, cmd_zone, sdram.apu, and res.res remain
    100% byte-for-byte untouched!

Usage:
  python3 tools/jl_boot_anim.py \\
    --base-flash work/mod/final/flash_custom_all.bin \\
    --unpacked-dir work/unpacked \\
    --out-flash work/mod/final/flash_boot_anim.bin \\
    --out-mov work/boot_assets/boot.mov \\
    --out-gif work/boot_assets/boot_anim_preview.gif
"""
import argparse
import hashlib
import json
import math
import os
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_repack   # noqa: E402
import jl_unpack   # noqa: E402

WIDTH = 432
HEIGHT = 240
SECTOR = 0x1000
AUDLOGO_START = 0x109000
AUDLOGO_END = 0x147000


def render_circle_loop_frames(
    width: int = WIDTH,
    height: int = HEIGHT,
    period_frames: int = 30,
    loops: int = 2,
    radius: float = 42.0,
    thickness: float = 7.0,
) -> list[bytes]:
    """Render a seamless looping circle spinner animation as raw RGB24 frames.

    Uses exact analytical signed-distance-field (SDF) anti-aliasing for silky-smooth
    rounded arc caps, subtle dark track ring, and gentle glow on a pure black background.
    """
    cx = width * 0.5
    cy = height * 0.5
    half_t = thickness * 0.5
    outer_pad = int(radius + half_t + 16)
    x0 = max(0, int(cx - outer_pad))
    x1 = min(width, int(cx + outer_pad) + 1)
    y0 = max(0, int(cy - outer_pad))
    y1 = min(height, int(cy + outer_pad) + 1)

    # Precompute polar coordinates inside the bounding box around the circle
    # (saves >75% of pixel work since the rest of the 432x240 frame is pure black)
    box_w = x1 - x0
    box_h = y1 - y0
    polar = []
    for py in range(y0, y1):
        dy = (py + 0.5) - cy
        row = []
        for px in range(x0, x1):
            dx = (px + 0.5) - cx
            dist = math.hypot(dx, dy)
            ang = math.atan2(dy, dx)
            row.append((dx, dy, dist, ang))
        polar.append(row)

    two_pi = 2.0 * math.pi
    base_black = bytearray(width * height * 3)
    unique_frames: list[bytes] = []

    for f in range(period_frames):
        t = f / period_frames  # [0, 1) strictly periodic!

        # Smooth Material-like breathing arc + steady rotation:
        #   head advances 2*pi + gentle ease wave; tail catches up seamlessly at t=1.
        rot = -math.pi * 0.5 + two_pi * t
        wave = 0.5 - 0.5 * math.cos(two_pi * t)  # 0 -> 1 -> 0 smoothly
        arc_span = (0.28 + 0.42 * wave) * two_pi  # sweeps 100°..252°..100°
        # Subtle phase lag so the arc feels dynamic and fluid while staying strictly periodic
        head = rot + 0.22 * math.sin(two_pi * t)
        tail = head - arc_span
        mid = 0.5 * (head + tail)
        half_span = 0.5 * arc_span

        # Rounded end-cap centers
        hx = radius * math.cos(head)
        hy = radius * math.sin(head)
        tx = radius * math.cos(tail)
        ty = radius * math.sin(tail)

        buf = bytearray(base_black)
        for ry in range(box_h):
            row = polar[ry]
            row_base = ((y0 + ry) * width + x0) * 3
            for rx in range(box_w):
                dx, dy, dist, ang = row[rx]
                ring_d = abs(dist - radius)
                if ring_d > half_t + 12.0:
                    continue

                # 1. Subtle dark gray full-circle track ring (#20242c)
                track_cov = max(0.0, min(1.0, (half_t + 0.6 - ring_d) / 1.2))
                r_col = 32.0 * track_cov
                g_col = 36.0 * track_cov
                b_col = 44.0 * track_cov

                # 2. Signed distance to the rounded-cap active arc
                # Wrap angle difference to [-pi, pi]
                da = (ang - mid + math.pi) % two_pi - math.pi
                if abs(da) <= half_span:
                    arc_sdf = ring_d - half_t
                else:
                    dh = math.hypot(dx - hx, dy - hy)
                    dt = math.hypot(dx - tx, dy - ty)
                    arc_sdf = min(dh, dt) - half_t

                # 3. Soft cool-white outer glow around active arc
                if arc_sdf < 9.0:
                    if arc_sdf > 0.0:
                        glow = math.exp(-0.28 * arc_sdf * arc_sdf) * 0.28
                        r_col += 145.0 * glow
                        g_col += 215.0 * glow
                        b_col += 255.0 * glow

                    # 4. Crisp anti-aliased white foreground arc with subtle gradient tail->head
                    cov = max(0.0, min(1.0, (0.65 - arc_sdf) / 1.3))
                    if cov > 0.0:
                        # Progress along arc: 0 at tail, 1 at head
                        prog = max(0.0, min(1.0, (da + half_span) / max(arc_span, 1e-6)))
                        # Tail is soft sky-white (#b8e0ff), head is pure crisp white (#ffffff)
                        fr = 188.0 + 67.0 * prog
                        fg = 226.0 + 29.0 * prog
                        fb = 255.0
                        inv = 1.0 - cov
                        r_col = r_col * inv + fr * cov
                        g_col = g_col * inv + fg * cov
                        b_col = b_col * inv + fb * cov

                off = row_base + rx * 3
                buf[off] = min(255, int(r_col + 0.5))
                buf[off + 1] = min(255, int(g_col + 0.5))
                buf[off + 2] = min(255, int(b_col + 0.5))

        unique_frames.append(bytes(buf))

    return unique_frames * loops


# NB: partitions=none is required. The DV17 hardware decoder only handles the macroblock
# partition types its own encoder emits; x264's 8x8/sub-8x8 P partitions decode as garbage
# (verified on-camera: IDR fine, every P-frame corrupt; partitions=none plays cleanly).
def encode_h264_annexb(frames: list[bytes], width: int, height: int, fps: int, crf: int = 18,
                       profile: str = "main", extra: str = "", keyint: int | None = None) -> bytes:
    """Encode raw RGB24 frames to JieLi-compatible H.264 Main (CABAC, poc_type=0, 0 B-frames)."""
    # Note: JieLi's hardware H.264 SPS parser (0x0404b8ea..0x0404b988) unconditionally
    # reads log2_max_pic_order_cnt_lsb_minus4 (requiring pic_order_cnt_type == 0!).
    # Setting bframes=1 with b-bias=-100 forces x264 to emit poc_type=0 while producing
    # zero B-frames (100% I + P slices only).
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", str(fps), "-i", "pipe:0",
        "-c:v", "libx264",
        "-profile:v", profile, "-level", "3.0",
        "-pix_fmt", "yuv420p",
        "-crf", str(crf),
        "-x264-params",
        f"cabac=1:bframes=2:b-pyramid=none:b-adapt=1:b-bias=-100:weightb=0:ref=1:slices=1:aud=0:"
        f"repeat-headers=1:weightp=0:8x8dct=0:partitions=none:scenecut=0:keyint={keyint or fps}:min-keyint={keyint or fps}"
        + (":" + extra if extra else ""),
        "-f", "h264", "pipe:1",
    ]
    raw_in = b"".join(frames)
    res = subprocess.run(cmd, input=raw_in, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    return res.stdout


def strip_sps_vui(sps_nalu: bytes) -> bytes:
    """Strip VUI parameters from an H.264 SPS NALU so vui_parameters_present_flag == 0.

    JieLi's hardware SPS parser (0x0404b93e..0x0404b988) reads vui_parameters_present_flag
    and immediately checks that the very next bit is rbsp_stop_one_bit (1); any VUI payload
    causes '---------dec sps err-------'. Stripping VUI leaves all slice headers unaffected.
    """
    raw = bytearray()
    i = 1
    while i < len(sps_nalu):
        if i + 2 < len(sps_nalu) and sps_nalu[i] == 0 and sps_nalu[i + 1] == 0 and sps_nalu[i + 2] == 3:
            raw.extend((0, 0))
            i += 3
        else:
            raw.append(sps_nalu[i])
            i += 1
    bits = "".join(f"{b:08b}" for b in raw)
    pos = 0

    def u(n: int) -> int:
        nonlocal pos
        v = int(bits[pos : pos + n], 2)
        pos += n
        return v

    def ue() -> int:
        nonlocal pos
        z = 0
        while bits[pos] == "0":
            z += 1
            pos += 1
        pos += 1
        v = ((1 << z) - 1) + (int(bits[pos : pos + z], 2) if z else 0)
        pos += z
        return v

    prof = u(8)
    u(8)  # constraint flags
    u(8)  # level_idc
    ue()  # sps_id
    if prof >= 100:
        cf = ue()
        if cf == 3:
            u(1)
        ue()
        ue()
        u(1)
        if u(1):
            raise RuntimeError("SPS scaling matrix not supported")
    ue()  # log2_max_frame_num_minus4
    poc = ue()
    if poc != 0:
        raise RuntimeError(f"JieLi hardware decoder requires pic_order_cnt_type == 0, got {poc}")
    ue()  # log2_max_pic_order_cnt_lsb_minus4
    ue()  # max_num_ref_frames
    u(1)  # gaps_in_frame_num_value_allowed_flag
    ue()  # pic_width_in_mbs_minus1
    ue()  # pic_height_in_map_units_minus1
    if u(1) != 1:
        raise RuntimeError("frame_mbs_only_flag must be 1")
    u(1)  # direct_8x8_inference_flag
    if u(1):  # frame_cropping_flag
        ue()
        ue()
        ue()
        ue()
    # Replace vui_parameters_present_flag with 0 + rbsp_stop_one_bit (1) + zero pad
    new_bits = bits[:pos] + "01"
    while len(new_bits) % 8 != 0:
        new_bits += "0"
    out_rbsp = bytes(int(new_bits[j : j + 8], 2) for j in range(0, len(new_bits), 8))
    out = bytearray([sps_nalu[0]])
    zeros = 0
    for b in out_rbsp:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


# ---------------------------------------------------------------------------
# Header conformance with the camera's own H.264 encoder.
#
# The DV17 hardware decoder decodes IDR frames from x264 fine, but turns every
# P-frame into macroblock garbage.  The slice header is parsed by the decoder
# hardware (no software slice parser exists in sdram.apu), and that hardware
# expects exactly what the camera's own encoder emits.  Diffing a real camera
# recording against x264 output shows the only structural slice-header
# difference is in P slices:
#     camera: num_ref_idx_active_override_flag=1, num_ref_idx_l0_active_minus1=0
#     x264:   num_ref_idx_active_override_flag=0
# The camera SPS also uses log2_max_frame_num=7, log2_max_poc_lsb=8 and
# max_num_ref_frames=1.  conform_to_camera() rewrites the headers bit-exactly
# (slice data is untouched; CABAC alignment bits are recomputed).
# ---------------------------------------------------------------------------
def _rbsp(nal: bytes) -> bytes:
    out = bytearray()
    zeros = 0
    for b in nal[1:]:
        if zeros >= 2 and b == 3:
            zeros = 0
            continue
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def _ebsp(header_byte: int, rbsp: bytes) -> bytes:
    out = bytearray([header_byte])
    zeros = 0
    for b in rbsp:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


class _BR:
    def __init__(self, data: bytes):
        self.d = data
        self.p = 0

    def u(self, n: int) -> int:
        v = 0
        for _ in range(n):
            v = (v << 1) | ((self.d[self.p >> 3] >> (7 - (self.p & 7))) & 1)
            self.p += 1
        return v

    def ue(self) -> int:
        z = 0
        while self.u(1) == 0:
            z += 1
        return (1 << z) - 1 + (self.u(z) if z else 0)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


class _BW:
    def __init__(self):
        self.bits: list[int] = []

    def u(self, n: int, v: int) -> None:
        for i in range(n - 1, -1, -1):
            self.bits.append((v >> i) & 1)

    def ue(self, v: int) -> None:
        v += 1
        n = v.bit_length()
        self.u(n - 1, 0)
        self.u(n, v)

    def se(self, v: int) -> None:
        self.ue(2 * v - 1 if v > 0 else -2 * v)

    def to_bytes(self) -> bytes:
        assert len(self.bits) % 8 == 0
        return bytes(int("".join(map(str, self.bits[i:i + 8])), 2) for i in range(0, len(self.bits), 8))


def _parse_sps(sps: bytes) -> dict:
    r = _BR(_rbsp(sps))
    s = {"profile": r.u(8), "constraints": r.u(8), "level": r.u(8), "sps_id": r.ue()}
    s["high"] = None
    if s["profile"] >= 100:
        cf = r.ue(); bdl = r.ue(); bdc = r.ue(); qpb = r.u(1)
        if cf != 1 or r.u(1):
            raise RuntimeError("High-profile SPS: need 4:2:0 and no scaling matrix")
        s["high"] = (cf, bdl, bdc, qpb)
    s["log2_mfn_m4"] = r.ue()
    if r.ue() != 0:
        raise RuntimeError("pic_order_cnt_type must be 0")
    s["log2_poc_m4"] = r.ue()
    s["max_ref"] = r.ue()
    s["gaps"] = r.u(1)
    s["w_mbs_m1"] = r.ue()
    s["h_mbs_m1"] = r.ue()
    if r.u(1) != 1:
        raise RuntimeError("frame_mbs_only_flag must be 1")
    s["direct8x8"] = r.u(1)
    s["crop"] = [r.ue() for _ in range(4)] if r.u(1) else None
    if r.u(1):
        raise RuntimeError("VUI must already be stripped")
    return s


def _write_sps(hdr_byte: int, s: dict) -> bytes:
    w = _BW()
    w.u(8, s["profile"]); w.u(8, s["constraints"]); w.u(8, s["level"]); w.ue(s["sps_id"])
    if s["high"]:
        cf, bdl, bdc, qpb = s["high"]
        w.ue(cf); w.ue(bdl); w.ue(bdc); w.u(1, qpb); w.u(1, 0)
    w.ue(s["log2_mfn_m4"]); w.ue(0); w.ue(s["log2_poc_m4"]); w.ue(s["max_ref"]); w.u(1, s["gaps"])
    w.ue(s["w_mbs_m1"]); w.ue(s["h_mbs_m1"]); w.u(1, 1); w.u(1, s["direct8x8"])
    if s["crop"]:
        w.u(1, 1)
        for c in s["crop"]:
            w.ue(c)
    else:
        w.u(1, 0)
    w.u(1, 0)          # vui_parameters_present_flag
    w.u(1, 1)          # rbsp_stop_one_bit
    while len(w.bits) % 8:
        w.u(1, 0)
    return _ebsp(hdr_byte, w.to_bytes())


def _check_pps(pps: bytes) -> None:
    r = _BR(_rbsp(pps))
    r.ue(); r.ue()
    if r.u(1) != 1:
        raise RuntimeError("conform_to_camera expects CABAC (entropy_coding_mode_flag=1)")
    if r.u(1) != 0 or r.ue() != 0:
        raise RuntimeError("unsupported PPS: bottom_field_pic_order / slice groups")
    if r.ue() != 0 or r.ue() != 0:
        raise RuntimeError("PPS num_ref_idx defaults must be 0")
    if r.u(1) != 0 or r.u(2) != 0:
        raise RuntimeError("weighted prediction must be off")
    r.se(); r.se(); r.se()
    if r.u(1) != 1:
        raise RuntimeError("deblocking_filter_control_present_flag must be 1")
    r.u(1)
    if r.u(1) != 0:
        raise RuntimeError("redundant_pic_cnt_present_flag must be 0")


def _rewrite_slice(nal: bytes, old: dict, new: dict, frame_num: int, poc_lsb: int, force_override: bool) -> bytes:
    nal_ref_idc = (nal[0] >> 5) & 3
    idr = (nal[0] & 0x1F) == 5
    r = _BR(_rbsp(nal))
    w = _BW()
    first_mb = r.ue(); slice_type = r.ue(); pps_id = r.ue()
    w.ue(first_mb); w.ue(slice_type); w.ue(pps_id)
    st = slice_type % 5
    if st not in (0, 2):
        raise RuntimeError(f"only I/P slices supported, got slice_type {slice_type}")
    fn = r.u(old["log2_mfn_m4"] + 4)
    if fn != frame_num % (1 << (old["log2_mfn_m4"] + 4)):
        raise RuntimeError(f"unexpected frame_num {fn} (expected {frame_num})")
    w.u(new["log2_mfn_m4"] + 4, frame_num % (1 << (new["log2_mfn_m4"] + 4)))
    if idr:
        w.ue(r.ue())                                  # idr_pic_id
    lsb = r.u(old["log2_poc_m4"] + 4)
    if lsb != poc_lsb % (1 << (old["log2_poc_m4"] + 4)):
        raise RuntimeError(f"unexpected pic_order_cnt_lsb {lsb} (expected {poc_lsb})")
    w.u(new["log2_poc_m4"] + 4, poc_lsb % (1 << (new["log2_poc_m4"] + 4)))
    if st == 0:                                       # P slice
        ovr = r.u(1)
        nref_m1 = r.ue() if ovr else 0
        if nref_m1 != 0:
            raise RuntimeError("P slice uses more than one reference")
        if ovr or force_override:
            w.u(1, 1); w.ue(0)
        else:
            w.u(1, 0)
        if r.u(1) != 0:
            raise RuntimeError("ref_pic_list_modification not supported")
        w.u(1, 0)
    if nal_ref_idc:
        if idr:
            w.u(1, r.u(1)); w.u(1, r.u(1))           # no_output_of_prior_pics, long_term_reference
        else:
            if r.u(1) != 0:
                raise RuntimeError("adaptive_ref_pic_marking not supported")
            w.u(1, 0)
    if st == 0:
        w.ue(r.ue())                                  # cabac_init_idc
    w.se(r.se())                                      # slice_qp_delta
    dis = r.ue(); w.ue(dis)
    if dis != 1:
        w.se(r.se()); w.se(r.se())                    # alpha / beta offsets
    while r.p & 7:                                    # cabac_alignment_one_bit(s)
        if r.u(1) != 1:
            raise RuntimeError("bad cabac_alignment_one_bit")
    while len(w.bits) % 8:
        w.u(1, 1)
    rb = _rbsp(nal)
    return _ebsp(nal[0], w.to_bytes() + rb[r.p >> 3:])


def conform_to_camera(sps: bytes, pps: bytes, frames: list[tuple[bytes, bool]],
                      mode: str = "camera") -> tuple[bytes, list[tuple[bytes, bool]]]:
    """mode: 'none' (re-serialise only, must be byte-identical), 'override'
    (P-slice num_ref_idx override only), 'camera' (override + camera SPS widths)."""
    _check_pps(pps)
    old = _parse_sps(sps)
    new = dict(old)
    if mode == "camera":
        new.update(log2_mfn_m4=3, log2_poc_m4=4, max_ref=1)
    new_sps = _write_sps(sps[0], new) if mode != "none" else sps
    if mode == "none" and _write_sps(sps[0], new) != sps:
        raise RuntimeError("SPS re-serialisation is not byte-identical")
    out = []
    n = 0
    for nal, is_idr in frames:
        if is_idr:
            n = 0
        if not (nal[0] >> 5) & 3:
            raise RuntimeError("non-reference pictures not supported")
        new_nal = _rewrite_slice(nal, old, new, n, 2 * n, mode != "none")
        if mode == "none" and new_nal != nal:
            raise RuntimeError("slice re-serialisation is not byte-identical")
        out.append((new_nal, is_idr))
        n += 1
    return new_sps, out


def split_annexb_nalus(bitstream: bytes) -> list[bytes]:
    """Split H.264 Annex-B bitstream into individual raw NALU payloads (without start codes)."""
    starts = []
    i = 0
    n = len(bitstream)
    while i < n - 3:
        if bitstream[i] == 0 and bitstream[i + 1] == 0:
            if bitstream[i + 2] == 1:
                starts.append((i, 3))
                i += 3
                continue
            if i + 3 < n and bitstream[i + 2] == 0 and bitstream[i + 3] == 1:
                starts.append((i, 4))
                i += 4
                continue
        i += 1
    nalus = []
    for idx, (pos, sc_len) in enumerate(starts):
        end = starts[idx + 1][0] if idx + 1 < len(starts) else n
        nalus.append(bitstream[pos + sc_len : end])
    return nalus


def build_jieli_mov(bitstream: bytes, width: int, height: int, fps: int, hdr_mode: str = "camera") -> bytes:
    """Package H.264 Baseline bitstream into the EXACT QuickTime MOV layout
    required by JieLi DV17 mov_unpkg (0x0403e1e6..0x0403e4f4).
    """
    nalus = split_annexb_nalus(bitstream)
    sps = None
    pps = None
    video_frames: list[tuple[bytes, bool]] = []  # (slice_nalu, is_idr)

    for nalu in nalus:
        if not nalu:
            continue
        ntype = nalu[0] & 0x1F
        if ntype == 7:
            if sps is None:
                sps = strip_sps_vui(nalu)
        elif ntype == 8:
            if pps is None:
                pps = nalu
        elif ntype in (1, 5):
            video_frames.append((nalu, ntype == 5))
        # Deliberately strip SEI (6) and AUD (9) so every frame in mdat is a single slice NALU!

    if not sps or not pps or not video_frames:
        raise RuntimeError(f"Invalid H.264 stream: sps={bool(sps)} pps={bool(pps)} frames={len(video_frames)}")

    # Self-check: a no-op re-serialisation must reproduce x264's bytes exactly.
    conform_to_camera(sps, pps, video_frames, "none")
    sps, video_frames = conform_to_camera(sps, pps, video_frames, hdr_mode)

    num_frames = len(video_frames)
    timescale = 1200  # Exact timescale emitted by JieLi mov_pkg (0x0401941a)
    if timescale % fps != 0:
        raise ValueError(f"fps={fps} must divide timescale={timescale}")
    sample_dur = timescale // fps
    duration = num_frames * sample_dur

    # 1. Exact 512-byte JieLi mov_pkg file header (0x040963e0 template + 0x0401a79a..0x0401a80a):
    #    0x00..0x13 (20B): ftyp
    #    0x14..0x1b ( 8B): wide
    #    0x1c..0x23 ( 8B): [be32(mdat_size), "mdat"]
    #    0x24..0x2b ( 8B): 00 00 01 d8 0c 00 00 00 (JieLi 476B private skip header inside mdat)
    #    0x2c..0x1ff     : "JKLJ" magic + video metadata (required by mov_unpkg @ 0x0403da46!)
    hdr512 = bytearray(512)
    hdr512[0:20] = struct.pack(">I4s4sI4s", 20, b"ftyp", b"qt  ", 0x20160421, b"qt  ")
    hdr512[20:28] = struct.pack(">I4s", 8, b"wide")
    hdr512[32:36] = b"mdat"
    hdr512[36:44] = bytes.fromhex("000001d80c000000")
    struct.pack_into("<I", hdr512, 44, 0x4A4C4B4A)  # "JKLJ" (checked by mov_unpkg @ 0x0403da46!)
    struct.pack_into("<I", hdr512, 48, fps)          # vframe_rate
    struct.pack_into("<I", hdr512, 52, width)        # width
    struct.pack_into("<I", hdr512, 56, height)       # height
    struct.pack_into("<I", hdr512, 76, fps)          # fps (mov_unpkg @ 0x0403da5a)
    struct.pack_into("<I", hdr512, 88, 512)          # thumb_off (512)
    struct.pack_into("<I", hdr512, 92, 0)            # thumb_len (0 = no thumbnail)

    mdat_payload = bytearray()
    frame_sizes: list[int] = []
    frame_offsets: list[int] = []
    keyframes: list[int] = []

    data_start = 512  # Video frames begin right after the 512-byte JieLi JKLJ header!
    for idx, (nalu, is_idr) in enumerate(video_frames):
        frame_offsets.append(data_start + len(mdat_payload))
        prefix = (
            struct.pack(">I", len(sps)) + sps + struct.pack(">I", len(pps)) + pps
            if is_idr else b""
        )
        # Match real camera mov_pkg frame layout verbatim:
        # 8-byte aligned frame with trailing 00 00 00 00 55 aa 66 cc INCLUDED inside the slice NALU length
        # (so both JieLi h264_dec @ 0x0404b7a0 AND ffmpeg AVCC parsers accept it cleanly!)
        raw_total = len(prefix) + 4 + len(nalu)
        pad = (-raw_total) & 7
        slice_with_footer = nalu + b"\x00" * (pad + 4) + b"\x55\xaa\x66\xcc"
        avcc_frame = prefix + struct.pack(">I", len(slice_with_footer)) + slice_with_footer
        if is_idr:
            keyframes.append(idx + 1)  # 1-based for stss
        mdat_payload += avcc_frame
        frame_sizes.append(len(avcc_frame))

    mdat_size = (512 - 28) + len(mdat_payload)  # includes 8B mdat hdr + 476B JKLJ hdr + frames
    struct.pack_into(">I", hdr512, 28, mdat_size)
    prefix_and_mdat = bytes(hdr512) + bytes(mdat_payload)

    # 2. Construct moov atoms with EXACT byte offsets matching mov_pkg & mov_unpkg!
    unity_matrix = struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)

    # mvhd: 108 bytes (moov + 8..115)
    mvhd = (
        struct.pack(">I4sIIIIIIH10s", 108, b"mvhd", 0, 0, 0, timescale, duration, 0x00010000, 0x0100, b"\x00" * 10)
        + unity_matrix
        + b"\x00" * 24
        + struct.pack(">I", 2)  # next_track_id = 2
    )
    assert len(mvhd) == 108

    # tkhd: 92 bytes (moov + 124..215) -> width @ moov+208, height @ moov+212
    tkhd = (
        struct.pack(">I4sIIIIIIIIHH", 92, b"tkhd", 0x0000000F, 0, 0, 1, 0, duration, 0, 0, 0, 0)
        + struct.pack(">HH", 0, 0)
        + unity_matrix
        + struct.pack(">II", width << 16, height << 16)
    )
    assert len(tkhd) == 92

    # edts: 36 bytes (8B edts + 28B elst) (moov + 216..251)
    elst = struct.pack(">I4sIIIII", 28, b"elst", 0, 1, duration, 0, 0x00010000)
    edts = struct.pack(">I4s", 36, b"edts") + elst
    assert len(edts) == 36

    # mdhd: 32 bytes (moov + 260..291) -> timescale @ moov+280
    mdhd = struct.pack(">I4sIIIIIHH", 32, b"mdhd", 0, 0, 0, timescale, duration, 0x0021, 0)
    assert len(mdhd) == 32

    # hdlr (vide): 45 bytes (moov + 292..336)
    hdlr_vide_name = b"\x0cVideoHandler"  # 13 bytes -> 32 + 13 = 45 bytes!
    hdlr_vide = struct.pack(">I4sI4s4sIII", 45, b"hdlr", 0, b"mhlr", b"vide", 0, 0, 0) + hdlr_vide_name
    assert len(hdlr_vide) == 45

    # vmhd: 20 bytes (moov + 345..364)
    vmhd = struct.pack(">I4sIHHHH", 20, b"vmhd", 1, 0, 0, 0, 0)
    assert len(vmhd) == 20

    # hdlr (dhlr/alis): 44 bytes (moov + 365..408)
    hdlr_data_name = b"\x0bDataHandler"  # 12 bytes -> 32 + 12 = 44 bytes!
    hdlr_data = struct.pack(">I4sI4s4sIII", 44, b"hdlr", 0, b"dhlr", b"alis", 0, 0, 0) + hdlr_data_name
    assert len(hdlr_data) == 44

    # dinf: 36 bytes (8B dinf + 28B dref) (moov + 409..444)
    url_atom = struct.pack(">I4sI", 12, b"alis", 1)
    dref = struct.pack(">I4sII", 28, b"dref", 0, 1) + url_atom
    dinf = struct.pack(">I4s", 36, b"dinf") + dref
    assert len(dinf) == 36

    # avcC: 19 + len(sps) + len(pps) bytes (starts @ moov+555, sps_len @ moov+569)
    avcc_body = (
        bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1])
        + struct.pack(">H", len(sps)) + sps
        + bytes([1])
        + struct.pack(">H", len(pps)) + pps
    )
    avcc = struct.pack(">I4s", 8 + len(avcc_body), b"avcC") + avcc_body
    assert len(avcc) == 19 + len(sps) + len(pps)

    # avc1: 86 + len(avcc) bytes (starts @ moov+469, tag 'avc1' @ moov+473)
    avc1_hdr = (
        struct.pack(">I4s6sH", 86 + len(avcc), b"avc1", b"\x00" * 6, 1)
        + struct.pack(">HH4sII", 0, 0, b"FFMP", 512, 512)
        + struct.pack(">HHII", width, height, 0x00480000, 0x00480000)
        + struct.pack(">IH", 0, 1)
        + b"\x00" * 32
        + struct.pack(">HH", 0x0018, 0xFFFF)
    )
    assert len(avc1_hdr) == 86
    avc1 = avc1_hdr + avcc

    # stsd: 16 + len(avc1) bytes (starts @ moov+453)
    stsd = struct.pack(">I4sII", 16 + len(avc1), b"stsd", 0, 1) + avc1

    # stts: 24 bytes
    stts = struct.pack(">I4sIIII", 24, b"stts", 0, 1, num_frames, sample_dur)
    assert len(stts) == 24

    # stss: 16 + 4*len(keyframes) bytes
    stss = struct.pack(">I4sII", 16 + 4 * len(keyframes), b"stss", 0, len(keyframes)) + b"".join(
        struct.pack(">I", k) for k in keyframes
    )

    # stsc: 28 bytes (1 sample per chunk)
    stsc = struct.pack(">I4sIIIII", 28, b"stsc", 0, 1, 1, 1, 1)
    assert len(stsc) == 28

    # stsz: 20 + 4*num_frames bytes
    stsz = struct.pack(">I4sIII", 20 + 4 * num_frames, b"stsz", 0, 0, num_frames) + b"".join(
        struct.pack(">I", sz) for sz in frame_sizes
    )

    # stco: 16 + 4*num_frames bytes
    stco = struct.pack(">I4sII", 16 + 4 * num_frames, b"stco", 0, num_frames) + b"".join(
        struct.pack(">I", off) for off in frame_offsets
    )

    # Wrap nested containers
    stbl_body = stsd + stts + stss + stsc + stsz + stco
    stbl = struct.pack(">I4s", 8 + len(stbl_body), b"stbl") + stbl_body

    minf_body = vmhd + hdlr_data + dinf + stbl
    minf = struct.pack(">I4s", 8 + len(minf_body), b"minf") + minf_body

    mdia_body = mdhd + hdlr_vide + minf
    mdia = struct.pack(">I4s", 8 + len(mdia_body), b"mdia") + mdia_body

    trak_body = tkhd + edts + mdia
    trak = struct.pack(">I4s", 8 + len(trak_body), b"trak") + trak_body

    moov_body = mvhd + trak
    # JieLi mov_unpkg (0x0403e212) strictly requires reading 1024 bytes from moov start!
    if 8 + len(moov_body) < 1024:
        pad_len = 1024 - (8 + len(moov_body))
        if pad_len < 8:
            pad_len = 8
        moov_body += struct.pack(">I4s", pad_len, b"free") + b"\x00" * (pad_len - 8)
    moov = struct.pack(">I4s", 8 + len(moov_body), b"moov") + moov_body

    mov = prefix_and_mdat + moov
    return mov


def verify_jieli_mov_unpkg(mov: bytes, expect_w: int, expect_h: int, expect_fps: int, expect_frames: int) -> None:
    """Exact offline simulator of JieLi DV17 mov_unpkg (0x0403d9e8..0x0403e4f4)."""
    # 0x0403d9fe..0x0403da78: 512B header checks ("ftyp", "qt  ", "wide", "JKLJ", thumb_len <= 102400)
    assert len(mov) >= 512, "MOV shorter than 512B header"
    assert mov[4:8] == b"ftyp" and mov[8:12] == b"qt  " and mov[24:28] == b"wide"
    assert mov[44:48] == b"JKLJ", f"Missing JieLi JKLJ magic at offset 44: {mov[44:48]!r}"
    thumb_len, = struct.unpack_from("<I", mov, 92)
    assert thumb_len <= 102400
    # 0x0403e1e6: mdat_size @ offset 28, moov starts at 28 + mdat_size
    mdat_size, = struct.unpack_from(">I", mov, 28)
    assert mov[32:36] == b"mdat", "Missing mdat at offset 32"
    moov_off = 28 + mdat_size
    moov = mov[moov_off:]
    assert len(moov) >= 1024, f"moov too short for mov_unpkg 1024B read ({len(moov)} B)"
    # 0x0403e222: moov tag @ +4
    moov_size, moov_tag = struct.unpack_from(">I4s", moov, 0)
    assert moov_tag == b"moov" and moov_off + moov_size == len(mov), "moov tag/size mismatch"
    # 0x0403e260..0x0403e278: width @ +208, height @ +212
    w_fp, h_fp = struct.unpack_from(">II", moov, 208)
    assert (w_fp >> 16) == expect_w and (h_fp >> 16) == expect_h, f"dim mismatch: {w_fp>>16}x{h_fp>>16}"
    # 0x0403e27c: timescale @ +280
    timescale, = struct.unpack_from(">I", moov, 280)
    # 0x0403e28a..0x0403e2aa: 'avc1' @ +473..476
    assert moov[473:477] == b"avc1", f"Expected 'avc1' @ moov+473, got {moov[473:477]!r}"
    # 0x0403e2b0..0x0403e2c2 & 0x0403e410: stsd_size @ +453..456
    stsd_size, = struct.unpack_from(">I", moov, 453)
    # 0x0403e2b8..0x0403e336: sps_len @ +569, pps_len @ +572+sps_len
    sps_len, = struct.unpack_from(">H", moov, 569)
    sps = moov[571 : 571 + sps_len]
    assert (sps[0] & 0x1F) == 7, "Bad SPS NALU"
    assert moov[571 + sps_len] == 1, "Expected 1 PPS"
    pps_len, = struct.unpack_from(">H", moov, 572 + sps_len)
    pps = moov[574 + sps_len : 574 + sps_len + pps_len]
    assert (pps[0] & 0x1F) == 8, "Bad PPS NALU"
    # 0x0403e336..0x0403e358: stts immediately after pps AND at moov+453+stsd_size!
    stts_off = 574 + sps_len + pps_len
    assert stts_off == 453 + stsd_size, f"stts offset mismatch: {stts_off} != {453 + stsd_size}"
    stts_sz, stts_tag, _, _, nframes, sample_dur = struct.unpack_from(">I4sIIII", moov, stts_off)
    assert stts_tag == b"stts" and nframes == expect_frames
    calc_fps = (timescale + (sample_dur >> 1)) // sample_dur
    assert calc_fps == expect_fps, f"fps mismatch: {calc_fps} != {expect_fps}"
    # 0x0403e3d6..0x0403e3f8: stss right after stts
    stss_off = stts_off + stts_sz
    stss_sz, stss_tag, _, nkeys = struct.unpack_from(">I4sII", moov, stss_off)
    assert stss_tag == b"stss" and nkeys >= 1
    # 0x0403e4b4..0x0403e4c6: stsc right after stss
    stsc_off = stss_off + stss_sz
    stsc_sz, stsc_tag = struct.unpack_from(">I4s", moov, stsc_off)
    assert stsc_tag == b"stsc"
    # 0x0403e4d6..0x0403e4ea: stsz right after stsc, stco right after stsz
    stsz_off = stsc_off + stsc_sz
    stsz_sz, stsz_tag, _, uniform, stsz_n = struct.unpack_from(">I4sIII", moov, stsz_off)
    assert stsz_tag == b"stsz" and uniform == 0 and stsz_n == expect_frames
    stco_off = stsz_off + stsz_sz
    stco_sz, stco_tag, _, stco_n = struct.unpack_from(">I4sII", moov, stco_off)
    assert stco_tag == b"stco" and stco_n == expect_frames
    # Verify every single frame in mdat has valid AVCC NALU chain + required 55 aa 66 cc footer!
    for i in range(expect_frames):
        fsz, = struct.unpack_from(">I", moov, stsz_off + 20 + 4 * i)
        foff, = struct.unpack_from(">I", moov, stco_off + 16 + 4 * i)
        assert mov[foff + fsz - 4 : foff + fsz] == b"\x55\xaa\x66\xcc", f"Frame {i}: missing 55 aa 66 cc footer!"
        pos, ntypes = 0, []
        while pos < fsz:
            nlen, = struct.unpack_from(">I", mov, foff + pos)
            assert pos + 4 + nlen <= fsz, f"Frame {i}: bad AVCC NALU len {nlen}"
            ntypes.append(mov[foff + pos + 4] & 0x1F)
            pos += 4 + nlen
        assert pos == fsz
        assert ntypes in ([1], [7, 8, 5]), f"Frame {i}: unexpected NALU sequence {ntypes}"
    print(f"  [OK] mov_unpkg exact simulator passed: {expect_w}x{expect_h} @ {calc_fps}fps, {nframes} frames, {nkeys} IDR keyframes, SPS={sps_len}B PPS={pps_len}B")


def make_black_jpeg(width: int = WIDTH, height: int = HEIGHT) -> bytes:
    """Generate a tiny baseline 432x240 pure-black JPEG for ani.pic fallback."""
    black = bytes(width * height * 3)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-i", "pipe:0",
        "-frames:v", "1", "-pix_fmt", "yuvj420p", "-q:v", "10", "-f", "mjpeg", "pipe:1",
    ]
    return subprocess.run(cmd, input=black, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout


def patch_ani_pic_boot_jpeg(stock_ani_pic: bytes, new_boot_jpeg: bytes) -> bytes:
    """Replace Page 0's boot JPEG in ani.pic (RU21) while preserving Page 1 (shutdown logo) verbatim."""
    assert stock_ani_pic[:4] == b"RU21"
    p0_off, = struct.unpack_from("<I", stock_ani_pic, 0x14)
    p1_off, = struct.unpack_from("<I", stock_ani_pic, 0x1C)
    assert p0_off == 0x20

    # Extract Page 1's untouched shutdown JPEG
    p1_rec_off = p1_off + 0x24
    _, _, _, _, p1_w, p1_h, p1_jlen, p1_joff = struct.unpack_from("<HHHHHHII", stock_ani_pic, p1_rec_off)
    p1_jpeg = stock_ani_pic[p1_joff : p1_joff + p1_jlen]
    assert p1_jpeg[:2] == b"\xff\xd8" and p1_jpeg[-2:] == b"\xff\xd9"

    pal_bytes = stock_ani_pic[p0_off + 0x38 : p0_off + 0x438]
    assert len(pal_bytes) == 0x400

    def build_page(base: int, w: int, h: int, jpeg: bytes) -> bytes:
        joff = base + 0x438
        data_crc = jl_unpack.crc16_xmodem(jpeg, 0)
        rec_body = struct.pack("<HHHHHII", data_crc, 0, 0x5C01, w, h, len(jpeg), joff)
        hdr_crc = jl_unpack.crc16_xmodem(rec_body, 0)
        rec = struct.pack("<H", hdr_crc) + rec_body
        hdr = (
            struct.pack("<IHHI", base + 0x18, 1, 0x0054, 0)
            + struct.pack("<IHHI", base + 0x24, 1, 0x0050, 0)
            + struct.pack("<III", 0x100, base + 0x38, 0x400)
            + rec
            + pal_bytes
        )
        assert len(hdr) == 0x438
        return hdr + jpeg

    page0 = build_page(0x20, WIDTH, HEIGHT, new_boot_jpeg)
    new_p1_off = 0x20 + len(page0)
    page1 = build_page(new_p1_off, p1_w, p1_h, p1_jpeg)

    file_hdr = bytearray(stock_ani_pic[:0x20])
    struct.pack_into("<I", file_hdr, 0x14, 0x20)
    struct.pack_into("<I", file_hdr, 0x1C, new_p1_off)
    return bytes(file_hdr) + page0 + page1


def force_crc16_tail(blob: bytes, target_size: int, target_crc: int) -> bytes:
    """Pad blob to target_size with 0xFF and choose the final 2 bytes so
    crc16_xmodem(result, 0) == target_crc.
    """
    if len(blob) + 2 > target_size:
        raise RuntimeError(f"Rebuilt audlogo.res ({len(blob):,} B) exceeds stock slot ({target_size:,} B)!")
    padded = blob + b"\xff" * (target_size - len(blob) - 2)
    cur = jl_unpack.crc16_xmodem(padded, 0)
    # Appending 2 big-endian bytes of `cur` drives crc16_xmodem to 0;
    # XORing target_crc into the CRC shift gives exact target_crc.
    # For CRC16-XMODEM: crc(M || [b0, b1]) = crc(M || [0, 0]) ^ ((b0<<8)|b1)
    # Wait: let's solve directly using linearity of the last 2 bytes!
    c0 = jl_unpack.crc16_xmodem(padded + b"\x00\x00", 0)
    # Compute basis for bit shifts in last 2 bytes? Even simpler:
    # In CRC16-XMODEM, appending 2 bytes X to M computes:
    # crc_out = crc_step16(cur ^ X), which is invertible! Actually let's just invert via crc(b0,b1)
    # Wait: for unreflected CRC-16/XMODEM, crc(padded || struct.pack(">H", cur)) == 0!
    # And crc(padded || b) is affine: crc(padded || (cur ^ x)) = crc(zeros_len || x) = crc16_xmodem(x, 0).
    # We want crc16_xmodem(x, 0) == target_crc -> invert 16-bit linear map over GF(2)!
    cols = []
    for bit in range(16):
        val = 1 << bit
        out = jl_unpack.crc16_xmodem(struct.pack(">H", val), 0)
        cols.append((out, val))
    # Gaussian elimination
    basis = {}
    for out, inp in cols:
        v, m = out, inp
        for b in sorted(basis.keys(), reverse=True):
            if (v >> b) & 1:
                bv, bm = basis[b]
                v ^= bv
                m ^= bm
        if v:
            basis[v.bit_length() - 1] = (v, m)
    v = c0 ^ target_crc
    x = 0
    for b in sorted(basis.keys(), reverse=True):
        if (v >> b) & 1:
            bv, bm = basis[b]
            v ^= bv
            x ^= bm
    assert v == 0
    res = padded + struct.pack(">H", x)
    assert len(res) == target_size
    assert jl_unpack.crc16_xmodem(res, 0) == target_crc
    return res


def decode_frames_md5(mov: bytes) -> str:
    """Decode a MOV with ffmpeg and return the per-frame MD5 list (for pixel-identity checks)."""
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".mov") as tf:
        tf.write(mov)
        tf.flush()
        res = subprocess.run(["ffmpeg", "-v", "error", "-i", tf.name, "-f", "framemd5", "-"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    lines = [l for l in res.stdout.decode().splitlines() if l and not l.startswith("#")]
    if not lines:
        raise RuntimeError("ffmpeg decoded no frames")
    return "\n".join(l.split(",")[-1].strip() for l in lines)


def export_preview_gif(frames: list[bytes], width: int, height: int, fps: int, out_gif: str, out_strip: str | None = None) -> None:
    """Export an animated GIF (and optional contact-sheet PNG) using ffmpeg."""
    os.makedirs(os.path.dirname(os.path.abspath(out_gif)), exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(fps), "-i", "pipe:0",
        "-vf", "split[s0][s1];[s0]palettegen=max_colors=64:stats_mode=single[p];[s1][p]paletteuse=dither=bayer",
        "-loop", "0", out_gif,
    ]
    subprocess.run(cmd, input=b"".join(frames), check=True)
    if out_strip:
        # 6 evenly-spaced frames from 1 loop tiled 3x2
        pick = [frames[i * (len(frames) // 6)] for i in range(6)]
        cmd2 = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-i", "pipe:0",
            "-vf", "tile=3x2:padding=4:margin=4:color=0x333333",
            "-frames:v", "1", out_strip,
        ]
        subprocess.run(cmd2, input=b"".join(pick), check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-flash", required=True, help="Base 2 MiB flash image currently on camera")
    ap.add_argument("--unpacked-dir", default="work/unpacked", help="Unpacked stock firmware dir")
    ap.add_argument("--fps", type=int, default=30, help="Animation FPS (must divide 1200, default 30)")
    ap.add_argument("--period-frames", type=int, default=30, help="Frames per full rotation loop (default 30 = 1.0s)")
    ap.add_argument("--loops", type=int, default=2, help="Number of seamless loops in boot.mov (default 2 = 2.0s)")
    ap.add_argument("--crf", type=int, default=18, help="H.264 CRF quality (lower = sharper, default 18)")
    ap.add_argument("--hdr-mode", choices=("camera", "override", "none"), default="camera",
                    help="H.264 header conformance with the camera encoder (default: camera)")
    ap.add_argument("--out-flash", required=True, help="Output 2 MiB flash image (ONLY audlogo.res changed)")
    ap.add_argument("--out-mov", default="work/boot_assets/boot.mov", help="Save generated boot.mov")
    ap.add_argument("--out-gif", default="work/boot_assets/boot_anim_preview.gif", help="Save animated GIF preview")
    ap.add_argument("--out-strip", default="work/boot_assets/boot_anim_strip.png", help="Save 3x2 filmstrip PNG")
    a = ap.parse_args()

    total_frames = a.period_frames * a.loops
    print(f"=== 1. Rendering {WIDTH}x{HEIGHT} @ {a.fps}fps looping circle ({a.loops} loops x {a.period_frames}f = {total_frames}f) ===")
    frames = render_circle_loop_frames(WIDTH, HEIGHT, a.period_frames, a.loops)

    print("=== 2. Encoding single-slice H.264 Baseline & muxing JieLi-exact boot.mov ===")
    h264 = encode_h264_annexb(frames, WIDTH, HEIGHT, a.fps, crf=a.crf)
    boot_mov = build_jieli_mov(h264, WIDTH, HEIGHT, a.fps, a.hdr_mode)
    ref_mov = build_jieli_mov(h264, WIDTH, HEIGHT, a.fps, "none")
    if decode_frames_md5(boot_mov) != decode_frames_md5(ref_mov):
        raise RuntimeError("header rewrite changed decoded pixels")
    print(f"  [OK] header mode '{a.hdr_mode}': decoded frames pixel-identical to x264 output")
    print(f"  Generated boot.mov: {len(boot_mov):,} bytes (H.264 raw: {len(h264):,} bytes)")

    verify_jieli_mov_unpkg(boot_mov, WIDTH, HEIGHT, a.fps, total_frames)

    os.makedirs(os.path.dirname(os.path.abspath(a.out_mov)), exist_ok=True)
    open(a.out_mov, "wb").write(boot_mov)

    # Double-check with ffmpeg decode that our JieLi MOV is 100% standard-compliant too!
    chk = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", a.out_mov, "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    assert chk.stderr.strip() == "", f"ffmpeg decode warnings: {chk.stderr}"
    print(f"  [OK] ffmpeg decoded {a.out_mov} cleanly with 0 errors")

    if a.out_gif:
        export_preview_gif(frames[:a.period_frames], WIDTH, HEIGHT, a.fps, a.out_gif, a.out_strip)
        print(f"  [OK] Saved preview GIF -> {a.out_gif}" + (f" and strip -> {a.out_strip}" if a.out_strip else ""))

    print("=== 3. Rebuilding ani.pic (black fallback) & repacking audlogo.res ===")
    base = open(a.base_flash, "rb").read()
    assert len(base) == 0x200000
    manifest = json.load(open(os.path.join(a.unpacked_dir, "manifest.json")))
    fa = next(f for f in manifest["files"] if f["name"] == "audlogo.res")
    aud_off, aud_size, aud_crc = fa["offset"], fa["size"], fa["data_crc"]
    assert aud_off == AUDLOGO_START

    stock_aud_dir = os.path.join(a.unpacked_dir, "audlogo_res")
    stock_ani_pic = open(os.path.join(stock_aud_dir, "ani.pic"), "rb").read()
    black_jpg = make_black_jpeg(WIDTH, HEIGHT)
    new_ani_pic = patch_ani_pic_boot_jpeg(stock_ani_pic, black_jpg)
    print(f"  ani.pic: {len(stock_ani_pic):,} B -> {len(new_ani_pic):,} B (saved {len(stock_ani_pic) - len(new_ani_pic):,} B, shutdown logo preserved)")

    with tempfile.TemporaryDirectory() as tmpdir:
        # Copy all stock audlogo files, replacing ani.pic and adding boot.mov
        entries = list(fa["respack"]["files"])
        for ent in entries:
            name = ent["name"]
            dst = os.path.join(tmpdir, name)
            if name == "ani.pic":
                open(dst, "wb").write(new_ani_pic)
            else:
                open(dst, "wb").write(open(os.path.join(stock_aud_dir, name), "rb").read())
        open(os.path.join(tmpdir, "boot.mov"), "wb").write(boot_mov)

        # Append boot.mov entry to respack manifest (nested SYDFS header has room for 31 files)
        max_idx = max(e["index"] for e in entries)
        new_files = entries + [{"name": "boot.mov", "type": 0, "index": max_idx + 1}]

        rebuilt_raw, _ = jl_repack.pack_respack(tmpdir, new_files)
        print(f"  audlogo.res raw packed: {len(rebuilt_raw):,} B (stock slot: {aud_size:,} B, headroom: {aud_size - len(rebuilt_raw):,} B)")
        rebuilt_aud = force_crc16_tail(rebuilt_raw, aud_size, aud_crc)
        print(f"  [OK] audlogo.res exact size ({len(rebuilt_aud):,} B) + exact stock CRC16 (0x{aud_crc:04x}) verified")

    # Splice ONLY audlogo.res into base flash image!
    img = bytearray(base)
    img[aud_off : aud_off + aud_size] = rebuilt_aud
    img = bytes(img)

    assert img[:aud_off] == base[:aud_off], "Bytes before audlogo.res changed!"
    assert img[aud_off + aud_size:] == base[aud_off + aud_size:], "Bytes after audlogo.res changed!"
    changed = [s for s in range(0, len(img), SECTOR) if img[s : s + SECTOR] != base[s : s + SECTOR]]
    assert all(AUDLOGO_START <= s < AUDLOGO_END for s in changed)
    print(f"  [OK] Changed 4 KiB sectors: {len(changed)} ({changed[0]:#x}..{changed[-1] + SECTOR:#x}), ALL strictly inside audlogo.res")

    # Full-image verification!
    jl_repack.verify_image(img)

    os.makedirs(os.path.dirname(os.path.abspath(a.out_flash)), exist_ok=True)
    open(a.out_flash, "wb").write(img)
    print(f"\nWrote {len(img):,} bytes -> {a.out_flash}")
    print(f"SHA-256: {hashlib.sha256(img).hexdigest()}")


if __name__ == "__main__":
    main()
