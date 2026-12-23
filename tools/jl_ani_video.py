#!/usr/bin/env python3
"""Encode any short video (+ audio) into the SUVCON dashcam's native boot animation.

Replaces ONLY audlogo.res (0x109000..0x147000, zero sdram.apu edits / zero brick risk):
  - ani.pic (Page 0): K deduplicated 432x240 baseline 4:2:0 JPEGs (Page 1 shutdown logo preserved)
  - ani.sty (Page 0): multi-frame UI_CTRL_ANIMATION frame table + valid page/reloc/entry CRC16s
  - poweron.adp     : synchronized IMA-ADPCM audio (aligned to firmware's 300 ms boot delay)

Example:
  python3 tools/jl_ani_video.py \\
    --video /path/to/startup.mp4 \\
    --base-flash work/mod/final/flash.bin \\
    --out-flash work/mod/final/flash_boot_ani.bin \\
    --preview-gif work/boot_assets/boot_preview.gif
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
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_repack
import jl_sounds
import jl_unpack

W, H = 432, 240
AUDLOGO_START = 0x109000
AUDLOGO_END = 0x147000
SECTOR = 0x1000


def crc16(data: bytes) -> int:
    return jl_unpack.crc16_xmodem(data, 0)


def probe_duration(path: str) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        path,
    ], text=True).strip()
    return float(out)


def has_audio_stream(path: str) -> bool:
    out = subprocess.check_output([
        "ffprobe", "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=codec_type",
        "-of", "default=noprint_wrappers=1:nokey=1",
        path,
    ], text=True).strip()
    return bool(out)


def strip_jpeg_comments(jpg: bytes) -> bytes:
    """Remove COM (FFFE) / APP1..APP15 markers while keeping clean baseline JFIF (FFE0)."""
    assert jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9", "not a valid JPEG"
    out = bytearray(b"\xff\xd8")
    i = 2
    n = len(jpg)
    while i < n:
        if jpg[i] != 0xFF:
            raise ValueError(f"unexpected byte {jpg[i]:#x} at {i}")
        while i < n and jpg[i] == 0xFF:
            i += 1
        if i >= n:
            break
        m = jpg[i]
        i += 1
        if m == 0xDA:  # SOS -> copy rest verbatim up to EOI
            out.extend(b"\xff\xda")
            out.extend(jpg[i:])
            break
        if m == 0xD9:
            out.extend(b"\xff\xd9")
            break
        ln = struct.unpack_from(">H", jpg, i)[0]
        seg = jpg[i:i + ln]
        i += ln
        # Keep APP0 (JFIF), DQT, SOF0, DHT, DRI; drop COM (FFFE) and non-JFIF APPx
        if m == 0xFE or (0xE1 <= m <= 0xEF):
            continue
        out.extend(bytes([0xFF, m]))
        out.extend(seg)
    return bytes(out)


def verify_jpeg_420_baseline(jpg: bytes, w: int = W, h: int = H) -> None:
    assert jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9"
    i = 2
    found_sof0 = False
    while i < len(jpg) - 2:
        if jpg[i] != 0xFF:
            raise ValueError("corrupt JPEG marker stream")
        while jpg[i] == 0xFF:
            i += 1
        m = jpg[i]
        i += 1
        if m == 0xDA:
            break
        ln = struct.unpack_from(">H", jpg, i)[0]
        if m == 0xC0:
            prec, jh, jw, nc = struct.unpack_from(">BHHB", jpg, i + 2)
            comps = [struct.unpack_from(">BBB", jpg, i + 8 + c * 3)[1] for c in range(nc)]
            assert prec == 8 and jw == w and jh == h, f"unexpected JPEG dims {jw}x{jh}"
            assert comps == [0x22, 0x11, 0x11], f"expected 4:2:0 chroma, got {comps}"
            found_sof0 = True
        elif m == 0xC2:
            raise ValueError("progressive JPEG not supported by DV17 decoder")
        i += ln
    assert found_sof0, "missing SOF0 baseline marker"


def vf_chain(fps: float, fit: str, start: float | None, end: float | None) -> str:
    parts = [f"fps={fps:.6f}"]
    if fit == "fill":
        parts.append(f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos")
        parts.append(f"crop={W}:{H}")
    elif fit == "contain":
        parts.append(f"scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos")
        parts.append(f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black")
    elif fit == "stretch":
        parts.append(f"scale={W}:{H}:flags=lanczos")
    else:
        raise ValueError(f"unknown fit mode {fit}")
    return ",".join(parts)


def extract_frames_and_dedup(
    video: str,
    fps: float,
    fit: str,
    dedup_mad: float,
    start: float | None,
    end: float | None,
    workdir: str,
) -> tuple[list[str], list[int]]:
    """Extract lossless PNG frames at target fps and deduplicate consecutive static frames.

    Returns (unique_png_paths, timeline_pic_ids) where timeline_pic_ids uses 1-based pic_id (1..K).
    """
    png_dir = os.path.join(workdir, "pngs")
    os.makedirs(png_dir, exist_ok=True)
    cmd = ["ffmpeg", "-v", "error"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    if end is not None:
        cmd += ["-to", f"{end:.3f}"]
    cmd += [
        "-i", video,
        "-vf", vf_chain(fps, fit, start, end),
        "-start_number", "0",
        os.path.join(png_dir, "f_%04d.png"),
    ]
    subprocess.run(cmd, check=True)

    # Also extract downscaled grayscale stream for fast, exact MAD comparison
    cmd_gray = ["ffmpeg", "-v", "error"]
    if start is not None:
        cmd_gray += ["-ss", f"{start:.3f}"]
    if end is not None:
        cmd_gray += ["-to", f"{end:.3f}"]
    cmd_gray += [
        "-i", video,
        "-vf", vf_chain(fps, fit, start, end) + ",scale=108:60:flags=area",
        "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1",
    ]
    gray_raw = subprocess.run(cmd_gray, check=True, capture_output=True).stdout
    fsz = 108 * 60
    all_pngs = sorted(os.path.join(png_dir, f) for f in os.listdir(png_dir) if f.endswith(".png"))
    nframes = min(len(all_pngs), len(gray_raw) // fsz)
    assert nframes > 0, "no frames extracted from video"

    unique_pngs: list[str] = []
    unique_grays: list[bytes] = []
    timeline: list[int] = []

    for i in range(nframes):
        g = gray_raw[i * fsz:(i + 1) * fsz]
        if unique_grays:
            # Compare against last kept frame (and also check if identical to any earlier kept frame)
            last_mad = sum(abs(a - b) for a, b in zip(g, unique_grays[-1])) / fsz
            if last_mad <= dedup_mad:
                timeline.append(len(unique_pngs))  # reuse last 1-based pic_id
                continue
            # Also check exact/near reuse of earlier static frame (e.g. return to black/logo)
            best_id = None
            best_mad = dedup_mad
            for idx, ug in enumerate(unique_grays):
                m = sum(abs(a - b) for a, b in zip(g, ug)) / fsz
                if m < best_mad:
                    best_mad = m
                    best_id = idx + 1
            if best_id is not None:
                timeline.append(best_id)
                continue
        unique_pngs.append(all_pngs[i])
        unique_grays.append(g)
        timeline.append(len(unique_pngs))

    assert len(unique_pngs) <= 255, f"too many unique frames ({len(unique_pngs)} > 255)"
    return unique_pngs, timeline


def encode_jpegs(unique_pngs: list[str], q: int, workdir: str) -> list[bytes]:
    jdir = os.path.join(workdir, f"jpg_q{q}")
    os.makedirs(jdir, exist_ok=True)
    # Batch encode using ffmpeg concat or per-file (K <= 60 is ~0.3 s in a single ffmpeg call via list)
    # Use a temporary numbered symlink dir so one ffmpeg invocation encodes all unique frames!
    sdir = os.path.join(workdir, f"sym_q{q}")
    os.makedirs(sdir, exist_ok=True)
    for idx, p in enumerate(unique_pngs):
        os.symlink(p, os.path.join(sdir, f"u_{idx:04d}.png"))
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-framerate", "1",
        "-i", os.path.join(sdir, "u_%04d.png"),
        "-c:v", "mjpeg",
        "-pix_fmt", "yuvj420p",
        "-huffman", "default",
        "-q:v", str(q),
        "-start_number", "0",
        os.path.join(jdir, "u_%04d.jpg"),
    ], check=True)
    jpegs = []
    for idx in range(len(unique_pngs)):
        raw = open(os.path.join(jdir, f"u_{idx:04d}.jpg"), "rb").read()
        clean = strip_jpeg_comments(raw)
        verify_jpeg_420_baseline(clean)
        jpegs.append(clean)
    return jpegs


def parse_stock_ani_pic(pic_bytes: bytes) -> tuple[bytes, bytes, bytes, int, int]:
    """Extract (p0_palette_1024, p1_palette_1024, p1_jpeg, p1_w, p1_h) from existing ani.pic."""
    magic, ver, npages, _ = struct.unpack_from("<4sIII", pic_bytes, 0)
    assert magic == b"RU21" and npages == 2, f"unexpected ani.pic header {magic!r} npages={npages}"
    _, p0_off = struct.unpack_from("<II", pic_bytes, 16)
    _, p1_off = struct.unpack_from("<II", pic_bytes, 24)

    def get_pal(poff):
        pal_desc_off, pal_n, _, _ = struct.unpack_from("<IHHI", pic_bytes, poff)
        assert pal_n == 1
        _, pal_data_off, pal_sz = struct.unpack_from("<III", pic_bytes, pal_desc_off)
        assert pal_sz == 0x400
        return pic_bytes[pal_data_off:pal_data_off + 0x400]

    p0_pal = get_pal(p0_off)
    p1_pal = get_pal(p1_off)
    pic_rec_off, p1_n, _, _ = struct.unpack_from("<IHHI", pic_bytes, p1_off + 12)
    assert p1_n == 1
    _, _, _, _, p1_w, p1_h, p1_len, p1_jpg_off = struct.unpack_from("<HHHHHHII", pic_bytes, pic_rec_off)
    p1_jpg = pic_bytes[p1_jpg_off:p1_jpg_off + p1_len]
    assert p1_jpg[:2] == b"\xff\xd8" and p1_jpg[-2:] == b"\xff\xd9"
    return p0_pal, p1_pal, p1_jpg, p1_w, p1_h


def build_ru21_page(base_off: int, palette: bytes, jpegs: list[bytes], w: int, h: int) -> bytes:
    assert len(palette) == 0x400
    k = len(jpegs)
    assert 1 <= k <= 255
    pal_desc_off = base_off + 0x18
    pic_recs_off = base_off + 0x24
    pal_data_off = pic_recs_off + k * 20
    jpg_data_off = pal_data_off + 0x400

    out = bytearray()
    out += struct.pack("<IHHI", pal_desc_off, 1, 0x0054, 0)
    out += struct.pack("<IHHI", pic_recs_off, k, 0x0050, 0)
    out += struct.pack("<III", 0x100, pal_data_off, 0x400)

    cur_off = jpg_data_off
    for j, jpg in enumerate(jpegs):
        dcrc = crc16(jpg)
        body = struct.pack("<HHHHHII", dcrc, 0x0000, 0x5C00 | (j + 1), w, h, len(jpg), cur_off)
        hcrc = crc16(body)
        out += struct.pack("<H", hcrc) + body
        cur_off += len(jpg)

    out += palette
    for jpg in jpegs:
        out += jpg
    return bytes(out)


def build_ani_pic(stock_pic: bytes, p0_jpegs: list[bytes]) -> bytes:
    p0_pal, p1_pal, p1_jpg, p1_w, p1_h = parse_stock_ani_pic(stock_pic)
    p0_off = 0x20
    p0_blob = build_ru21_page(p0_off, p0_pal, p0_jpegs, W, H)
    p1_off = p0_off + len(p0_blob)
    p1_blob = build_ru21_page(p1_off, p1_pal, [p1_jpg], p1_w, p1_h)

    hdr = struct.pack("<4sIIIIIII", b"RU21", 0x00010101, 2, 0x87583A20, 0, p0_off, 1, p1_off)
    res = hdr + p0_blob + p1_blob

    # Self-verify every record CRC and offset
    for p_idx, expected_n in ((0, len(p0_jpegs)), (1, 1)):
        pid, poff = struct.unpack_from("<II", res, 16 + p_idx * 8)
        assert pid == p_idx
        rec_off, n_pic, _, _ = struct.unpack_from("<IHHI", res, poff + 12)
        assert n_pic == expected_n
        for j in range(n_pic):
            rec = res[rec_off + j * 20:rec_off + (j + 1) * 20]
            hcrc, dcrc, f1, f2, rw, rh, rlen, roff = struct.unpack("<HHHHHHII", rec)
            assert hcrc == crc16(rec[2:]), f"bad hcrc page {p_idx} rec {j}"
            payload = res[roff:roff + rlen]
            assert dcrc == crc16(payload), f"bad dcrc page {p_idx} rec {j}"
            assert payload[:2] == b"\xff\xd8" and payload[-2:] == b"\xff\xd9"
            assert f2 == (0x5C00 | (j + 1))
    return res


def build_ani_sty(stock_sty: bytes, base_sty: bytes, pic_ids: list[int], period_ms: int, loops: int = 1) -> bytes:
    """Build multi-frame ani.sty (Page 0 expanded with frame list; Page 1 preserved from base_sty)."""
    assert len(stock_sty) == 0x240 and stock_sty[0x11] == 2
    assert 1 <= len(pic_ids) <= 1000
    assert 10 <= period_ms <= 15000

    # Clean Page 0 body (0x00..0xeb, 236 bytes) + 20-byte reloc table (0xec..0xff)
    p0_body = bytearray(stock_sty[0x40:0x12C])
    p0_relocs = stock_sty[0x12C:0x140]
    assert len(p0_body) == 0xEC and len(p0_relocs) == 0x14

    struct.pack_into("<H", p0_body, 0x60, loops)
    struct.pack_into("<I", p0_body, 0x64, period_ms)
    struct.pack_into("<I", p0_body, 0x68, 0x00EC)  # relocated pointer to new frame_list

    frame_list = struct.pack(f"<{1 + len(pic_ids)}H", len(pic_ids), *pic_ids)
    if len(frame_list) % 4:
        frame_list += b"\x00" * (4 - (len(frame_list) % 4))

    new_p0 = bytes(p0_body) + frame_list + p0_relocs

    # Preserve Page 1 (shutdown screen) verbatim from base_sty
    p1_off_old, p1_sz_old, p1_roff_old, p1_rsz_old, _, _, _ = struct.unpack_from("<IIIHHHH", base_sty, 0x2C)
    new_p1 = base_sty[p1_off_old:p1_off_old + p1_sz_old]
    p1_rel_delta = p1_roff_old - p1_off_old

    hdr = bytearray(stock_sty[:0x18])
    struct.pack_into("<I", hdr, 0x0C, len(new_p0) + len(new_p1))

    p0_off = 0x40
    p0_roff = p0_off + len(new_p0) - len(p0_relocs)
    e0_head = struct.pack("<IIIH", p0_off, len(new_p0), p0_roff, len(p0_relocs))
    e0 = e0_head + struct.pack("<HHH", crc16(new_p0), crc16(p0_relocs), crc16(e0_head))

    p1_off = p0_off + len(new_p0)
    p1_roff = p1_off + p1_rel_delta
    p1_relocs = new_p1[p1_rel_delta:p1_rel_delta + p1_rsz_old]
    e1_head = struct.pack("<IIIH", p1_off, len(new_p1), p1_roff, p1_rsz_old)
    e1 = e1_head + struct.pack("<HHH", crc16(new_p1), crc16(p1_relocs), crc16(e1_head))

    res = bytes(hdr) + e0 + e1 + new_p0 + new_p1

    # Self-verify both pages exactly as 0x0400d336 does
    for idx in range(2):
        ent = res[0x18 + idx * 20:0x18 + (idx + 1) * 20]
        poff, psz, roff, rsz, pcrc, rcrc, ecrc = struct.unpack("<IIIHHHH", ent)
        assert ecrc == crc16(ent[:14]), f"bad entry CRC page {idx}"
        assert pcrc == crc16(res[poff:poff + psz]), f"bad page CRC page {idx}"
        assert rcrc == crc16(res[roff:roff + rsz]), f"bad reloc CRC page {idx}"
        for r in struct.unpack_from(f"<{rsz // 2}H", res, roff):
            ptr = struct.unpack_from("<I", res, poff + r)[0]
            assert 0 <= ptr < psz - rsz, f"reloc target {ptr:#x} out of bounds on page {idx}"
    return res


def detect_leading_silence_ms(video: str, start: float | None, end: float | None, thresh: int = 80) -> int:
    cmd = ["ffmpeg", "-v", "error"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    if end is not None:
        cmd += ["-to", f"{end:.3f}"]
    cmd += ["-i", video, "-vn", "-ac", "1", "-ar", "1000", "-f", "s16le", "pipe:1"]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    for ms, s in enumerate(samples):
        if abs(s) > thresh:
            return ms
    return len(samples)


def extract_and_encode_audio(
    video: str,
    audio_start_s: float,
    audio_dur_s: float,
    rate: int,
    raw_audio: bool,
    gain_mode: str,
) -> tuple[bytes, list[int], float]:
    """Extract mono PCM at `rate`, normalize/EQ for dashcam speaker, encode IMA-ADPCM."""
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{audio_start_s:.3f}", "-t", f"{audio_dur_s:.3f}",
           "-i", video, "-vn", "-ac", "1", "-ar", str(rate), "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"]
    pcm_raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    samples = list(struct.unpack(f"<{len(pcm_raw) // 2}h", pcm_raw))
    if not samples:
        return b"\x00" * 64, [0] * 128, 99.0

    if not raw_audio:
        # Measure peak first so auto-gain brings quiet clips (like startup_720p peak=2700) up cleanly
        peak = max(abs(x) for x in samples) or 1
        if gain_mode == "auto":
            gain_db = min(22.0, max(-6.0, 20.0 * math.log10(28000.0 / peak)))
        else:
            gain_db = float(gain_mode)
        af = [
            "highpass=f=220",
            f"lowpass=f={min(12000, int(rate * 0.45))}",
            f"volume={gain_db:.2f}dB",
            "alimiter=limit=0.92:level=disabled",
        ]
        if audio_dur_s > 0.15:
            af.append(f"afade=t=out:st={max(0.0, audio_dur_s - 0.04):.3f}:d=0.04")
        cmd2 = ["ffmpeg", "-v", "error", "-ss", f"{audio_start_s:.3f}", "-t", f"{audio_dur_s:.3f}",
                "-i", video, "-vn", "-ac", "1", "-af", ",".join(af),
                "-ar", str(rate), "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"]
        pcm_raw = subprocess.run(cmd2, check=True, capture_output=True).stdout
        samples = list(struct.unpack(f"<{len(pcm_raw) // 2}h", pcm_raw))

    # Trim trailing inaudible tail (50 ms window RMS < 1.0% of peak, ~-40 dB) with 120 ms margin
    out_peak = max(abs(x) for x in samples) or 1
    win = max(1, rate // 20)  # 50 ms
    rms_thresh = max(40.0, out_peak * 0.012)
    tail_keep = len(samples)
    while tail_keep > rate // 4:
        chunk = samples[max(0, tail_keep - win):tail_keep]
        rms = math.sqrt(sum(x * x for x in chunk) / len(chunk))
        if rms >= rms_thresh:
            break
        tail_keep -= win
    tail_keep = min(len(samples), tail_keep + int(rate * 0.12))
    samples = samples[:tail_keep]
    # Short 30 ms fade-out at the trimmed tail so there is never a click
    fade_n = min(len(samples), int(rate * 0.03))
    for i in range(fade_n):
        samples[len(samples) - fade_n + i] = int(samples[len(samples) - fade_n + i] * (fade_n - 1 - i) / max(1, fade_n))

    adp = jl_sounds.adpcm_encode(samples)
    back = jl_sounds.adpcm_decode(adp)[:len(samples)]
    sig = sum(x * x for x in samples) / max(1, len(samples))
    err = sum((x - y) ** 2 for x, y in zip(samples, back)) / max(1, len(samples))
    snr = 10.0 * math.log10(sig / err) if err > 0 and sig > 0 else 99.0
    return adp, back, snr


def make_preview_gif(jpegs: list[bytes], pic_ids: list[int], period_ms: int, out_gif: str, workdir: str) -> None:
    pdir = os.path.join(workdir, "preview_frames")
    os.makedirs(pdir, exist_ok=True)
    for t, pid in enumerate(pic_ids):
        open(os.path.join(pdir, f"t_{t:04d}.jpg"), "wb").write(jpegs[pid - 1])
    fps = 1000.0 / period_ms
    os.makedirs(os.path.dirname(os.path.abspath(out_gif)), exist_ok=True)
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-framerate", f"{fps:.4f}",
        "-i", os.path.join(pdir, "t_%04d.jpg"),
        "-vf", "split[s0][s1];[s0]palettegen=max_colors=256[p];[s1][p]paletteuse=dither=bayer",
        out_gif,
    ], check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video", required=True, help="input video file (MP4/MOV/GIF/etc.)")
    ap.add_argument("--base-flash", required=True,
                    help="base 2 MiB flash image (only audlogo.res is modified)")
    ap.add_argument("--unpacked-dir", default="work/unpacked")
    ap.add_argument("--out-flash", required=True, help="output 2 MiB flash image")
    ap.add_argument("--fps", type=float, default=15.0, help="target frame rate (default 15.0)")
    ap.add_argument("--period-ms", type=int, default=None, help="explicit ms per frame (overrides --fps)")
    ap.add_argument("--start", type=float, default=None, help="trim video start (s)")
    ap.add_argument("--end", type=float, default=None, help="trim video end (s)")
    ap.add_argument("--fit", choices=("fill", "contain", "stretch"), default="fill",
                    help="how to fit video into 432x240 (default fill = aspect-preserving center crop)")
    ap.add_argument("--dedup-mad", type=float, default=0.45,
                    help="luma MAD threshold (0..255) to reuse an identical/static frame (default 0.45)")
    ap.add_argument("--quality", default="auto",
                    help="ffmpeg MJPEG -q:v (2=best..31=smallest) or 'auto' to pick sharpest that fits")
    ap.add_argument("--audio-rate", type=int, default=32000,
                    help="poweron.adp sample rate (32000 for v7b firmware, 8000 for stock)")
    ap.add_argument("--audio-delay-ms", type=int, default=300,
                    help="firmware delay before poweron.adp starts after boot screen appears (default 300 ms)")
    ap.add_argument("--audio-gain", default="auto",
                    help="'auto' (normalize to -1 dBFS) or explicit dB float (e.g. 6.0)")
    ap.add_argument("--audio-raw", action="store_true", help="skip audio normalization/EQ")
    ap.add_argument("--no-audio", action="store_true", help="keep existing poweron.adp from base flash")
    ap.add_argument("--keep-unused", action="store_true", help="do not shrink the 10 never-played .adp clips")
    ap.add_argument("--preview-gif", default=None, help="write animated GIF preview of exact LCD frames")
    ap.add_argument("--out-wav", default=None, help="write decoded ADPCM WAV preview of poweron.adp")
    a = ap.parse_args()

    video = os.path.expanduser(a.video)
    period_ms = a.period_ms if a.period_ms is not None else max(20, int(round(1000.0 / a.fps)))
    fps = 1000.0 / period_ms

    base = open(a.base_flash, "rb").read()
    assert len(base) == 0x200000
    manifest = json.load(open(os.path.join(a.unpacked_dir, "manifest.json")))
    fa = next(f for f in manifest["files"] if f["name"] == "audlogo.res")
    aud_off, aud_size, aud_crc = fa["offset"], fa["size"], fa["data_crc"]
    assert aud_off == AUDLOGO_START
    entries = list(fa["respack"]["files"])
    names = {e["name"] for e in entries}

    stock_sty = open(os.path.join(a.unpacked_dir, "audlogo_res", "ani.sty"), "rb").read()
    stock_pic = open(os.path.join(a.unpacked_dir, "audlogo_res", "ani.pic"), "rb").read()

    vid_dur = probe_duration(video)
    eff_start = a.start or 0.0
    eff_end = a.end if a.end is not None else vid_dur
    clip_dur = max(0.1, eff_end - eff_start)

    with tempfile.TemporaryDirectory() as td:
        cur_dir = os.path.join(td, "cur")
        os.makedirs(cur_dir)
        cur = jl_unpack.unpack_respack(base[aud_off:aud_off + aud_size])
        assert cur["header_crc_ok"] and cur["list_crc_ok"]
        for e in cur["entries"]:
            assert e["data_crc_ok"], f"base audlogo.res entry {e['name']} CRC bad"
            open(os.path.join(cur_dir, e["name"]), "wb").write(e["data"])

        base_sty = open(os.path.join(cur_dir, "ani.sty"), "rb").read()

        if not a.keep_unused:
            for n in sorted(names - jl_sounds.USED_CLIPS):
                if n.endswith(".adp"):
                    open(os.path.join(cur_dir, n), "wb").write(b"\x00" * 64)

        print(f"Video: {video} ({clip_dur:.2f} s) -> {W}x{H} @ {fps:.2f} fps ({period_ms} ms/frame, fit={a.fit})")
        unique_pngs, timeline = extract_frames_and_dedup(video, fps, a.fit, a.dedup_mad, a.start, a.end, td)
        print(f"  frames: {len(timeline)} ticks ({len(timeline) * period_ms / 1000:.2f} s), "
              f"{len(unique_pngs)} unique JPEGs (saved {len(timeline) - len(unique_pngs)} static frames)")

        # Audio sync against firmware's 300 ms boot delay
        if not a.no_audio and has_audio_stream(video):
            lead_ms = detect_leading_silence_ms(video, a.start, a.end)
            if lead_ms >= a.audio_delay_ms:
                audio_trim_s = a.audio_delay_ms / 1000.0
                pad_frames = 0
                sync_note = f"trimmed {a.audio_delay_ms} ms from {lead_ms} ms leading silence (0 ms A/V offset)"
            else:
                audio_trim_s = lead_ms / 1000.0
                pad_ms = a.audio_delay_ms - lead_ms
                pad_frames = int(round(pad_ms / period_ms))
                timeline = [timeline[0]] * pad_frames + timeline
                sync_note = (f"prepended {pad_frames} hold frames ({pad_frames * period_ms} ms) "
                             f"+ trimmed {lead_ms} ms leading silence")
            anim_dur_s = len(timeline) * period_ms / 1000.0
            max_audio_s = max(0.1, anim_dur_s - a.audio_delay_ms / 1000.0)
            adp, back_pcm, snr = extract_and_encode_audio(
                video, eff_start + audio_trim_s, max_audio_s, a.audio_rate, a.audio_raw, a.audio_gain
            )
            open(os.path.join(cur_dir, "poweron.adp"), "wb").write(adp)
            print(f"  audio: {len(back_pcm) / a.audio_rate:.2f} s @ {a.audio_rate} Hz -> {len(adp):,} B "
                  f"(ADPCM SNR {snr:.1f} dB; {sync_note})")
            if a.out_wav:
                os.makedirs(os.path.dirname(os.path.abspath(a.out_wav)), exist_ok=True)
                with wave.open(a.out_wav, "wb") as wv:
                    wv.setnchannels(1)
                    wv.setsampwidth(2)
                    wv.setframerate(a.audio_rate)
                    wv.writeframes(struct.pack(f"<{len(back_pcm)}h", *back_pcm))

        new_sty = build_ani_sty(stock_sty, base_sty, timeline, period_ms, loops=1)
        open(os.path.join(cur_dir, "ani.sty"), "wb").write(new_sty)
        print(f"  ani.sty: {len(new_sty)} B ({len(timeline)} ticks x {period_ms} ms = {len(timeline) * period_ms} ms)")

        # Encode JPEGs and pick sharpest quality that fits audlogo.res (<= aud_size - 2)
        def try_quality(q: int):
            jpgs = encode_jpegs(unique_pngs, q, td)
            pic = build_ani_pic(stock_pic, jpgs)
            open(os.path.join(cur_dir, "ani.pic"), "wb").write(pic)
            raw_pack, _ = jl_repack.pack_respack(cur_dir, entries)
            return jpgs, pic, raw_pack

        if a.quality == "auto":
            chosen = None
            lo, hi = 2, 31
            while lo <= hi:
                mid = (lo + hi) // 2
                jpgs, pic, raw_pack = try_quality(mid)
                if len(raw_pack) + 2 <= aud_size:
                    chosen = (mid, jpgs, pic, raw_pack)
                    hi = mid - 1  # try sharper
                else:
                    lo = mid + 1  # need smaller
            if chosen is None:
                raise SystemExit(
                    f"Even at q=31 ({len(raw_pack):,} B) animation exceeds audlogo.res ({aud_size:,} B). "
                    f"Lower --fps or trim --end."
                )
            q_used, best_jpgs, best_pic, raw_pack = chosen
        else:
            q_used = int(a.quality)
            best_jpgs, best_pic, raw_pack = try_quality(q_used)
            if len(raw_pack) + 2 > aud_size:
                raise SystemExit(
                    f"q={q_used} packed to {len(raw_pack):,} B > audlogo.res slot {aud_size:,} B "
                    f"(use --quality auto or higher q)"
                )

        jpg_total = sum(len(j) for j in best_jpgs)
        print(f"  ani.pic: {len(best_pic):,} B (q={q_used}, {len(best_jpgs)} JPEGs = {jpg_total:,} B, "
              f"avg {jpg_total // len(best_jpgs):,} B/frame)")
        print(f"  audlogo.res: {len(raw_pack):,} B / {aud_size:,} B "
              f"(headroom {aud_size - len(raw_pack):,} B)")

        if a.preview_gif:
            make_preview_gif(best_jpgs, timeline, period_ms, a.preview_gif, td)
            print(f"  preview GIF: {a.preview_gif}")

        new_aud = jl_sounds.force_crc16_tail(raw_pack, aud_size, aud_crc)

    img = bytearray(base)
    img[aud_off:aud_off + aud_size] = new_aud
    img = bytes(img)
    assert img[:aud_off] == base[:aud_off] and img[aud_off + aud_size:] == base[aud_off + aud_size:]
    changed = [s for s in range(0, len(img), SECTOR) if img[s:s + SECTOR] != base[s:s + SECTOR]]
    assert all(AUDLOGO_START <= s < AUDLOGO_END for s in changed)
    print(f"  changed sectors: {len(changed)} (all inside audlogo.res 0x109000..0x147000)")
    jl_repack.verify_image(img)
    os.makedirs(os.path.dirname(os.path.abspath(a.out_flash)), exist_ok=True)
    open(a.out_flash, "wb").write(img)
    print(f"Wrote {a.out_flash}  SHA-256 {hashlib.sha256(img).hexdigest()}")


if __name__ == "__main__":
    main()
