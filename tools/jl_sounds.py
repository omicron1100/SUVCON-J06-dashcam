#!/usr/bin/env python3
"""
Replace sound clips (*.adp) in the SUVCON dash cam's audlogo.res.

Clip format at the default --rate 8000 (verified against the firmware decoder @ 0x040449de, step table 0x040957c8,
index table 0x040935e0, and against the stock clips): headerless IMA ADPCM, mono, 8 kHz,
4 bits/sample, LOW nibble first, predictor and step index both starting at 0.
About 4,000 bytes per second.

Only poweron.adp, poweroff.adp and olight.adp are referenced by the firmware. The other 10
clips are never played, so --shrink-unused can replace them with 64 B of silence to free
about 175 KB.

Timing limits (see docs/CUSTOMIZING.md): the startup sound starts 300 ms into the
~4.0 s boot screen, and the shutdown sound plays during the ~2.0 s power-off screen.
Each is stopped when its screen closes.

The output keeps audlogo.res at its exact stock size and CRC16 (CRC-forcing tail), so it can
be flashed with tools/jl_flash_res.py.

  python3 tools/jl_sounds.py --base-flash work/mod/final/flash.bin \\
      --set poweron.adp=/path/to/startup.mp3 --start 0.34 --end 4.10 \\
      --out-flash work/mod/final/flash_sounds.bin
"""
import argparse
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_repack   # noqa: E402
import jl_unpack   # noqa: E402
from jl_boot_anim import force_crc16_tail  # noqa: E402

SECTOR = 0x1000
AUDLOGO_START, AUDLOGO_END = 0x109000, 0x147000
USED_CLIPS = {"poweron.adp", "poweroff.adp", "olight.adp"}
RATE = 8000

STEP = [7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66,
        73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408,
        449, 494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
        2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630,
        9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767]
IDX = [-1, -1, -1, -1, 2, 4, 6, 8] * 2


def check_tables_against_firmware(sdram_path: str) -> None:
    d = open(sdram_path, "rb").read()
    fw_step = list(struct.unpack_from("<89I", d, 0x040957C8 - 0x04000000))
    fw_idx = list(struct.unpack_from("<16i", d, 0x040935E0 - 0x04000000))
    assert fw_step == STEP and fw_idx == IDX, "firmware ADPCM tables differ from the encoder's"


def _step(pred: int, idx: int, n: int) -> tuple[int, int]:
    s = STEP[idx]
    diff = s >> 3
    if n & 4:
        diff += s
    if n & 2:
        diff += s >> 1
    if n & 1:
        diff += s >> 2
    pred = pred - diff if n & 8 else pred + diff
    pred = max(-32768, min(32767, pred))
    idx = max(0, min(88, idx + IDX[n]))
    return pred, idx


def adpcm_decode(b: bytes) -> list[int]:
    pred = idx = 0
    out = []
    for byte in b:
        for n in (byte & 15, byte >> 4):
            pred, idx = _step(pred, idx, n)
            out.append(pred)
    return out


def adpcm_encode(pcm: list[int]) -> bytes:
    """IMA ADPCM encoder; picks each nibble by exhaustive search (best reconstruction)."""
    pred = idx = 0
    nibbles = []
    for x in pcm:
        best = None
        for n in range(16):
            p, _ = _step(pred, idx, n)
            e = abs(p - x)
            if best is None or e < best[0]:
                best = (e, n)
        n = best[1]
        pred, idx = _step(pred, idx, n)
        nibbles.append(n)
    if len(nibbles) % 2:
        nibbles.append(0)
    return bytes(nibbles[i] | (nibbles[i + 1] << 4) for i in range(0, len(nibbles), 2))


# ani.sty: 24-byte file header + N x 20-byte page directory entries (Page 0 @ 0x18 = boot,
# Page 1 @ 0x2c = off), followed by each page's 256-byte layout block (0x40..0x140, 0x140..0x240).
# Each page has a type-0x0d animation element {u16 loops, u16 0xffff, u32 period_ms, frame list}
# (stock: loops=1; boot 4000 ms, off 2000 ms). The UI library (0x0406639c) starts a 24-bit timer
# with period_ms and sends ON_CHANGE 11 after the last frame of the last loop.
# CRITICAL: the UI file loader (0x0400d336, "ui_file_crc_err") verifies THREE CRC16-XMODEM values
# in each 20-byte page directory entry (with 10 retries, returning NULL on mismatch):
#   +0x0e (u16): crc16_xmodem(page[page_off : page_off + page_size])
#   +0x10 (u16): crc16_xmodem(reloc[reloc_off : reloc_off + reloc_size])
#   +0x12 (u16): crc16_xmodem(entry[0:14])
# Any edit to a page (such as boot screen duration) MUST recompute its +0x0e page CRC16, or the
# firmware rejects that page completely while other pages in ani.sty continue to load normally.
ANI_TIME = {"boot": (0x18, 0x90, 0x0D525E5C, 0xA4), "off": (0x2C, 0x190, 0x0DC5BA26, 0x1A4)}


def _ani_check(d: bytes, which: str) -> tuple[int, int]:
    ent_off, rec, elem_id, off = ANI_TIME[which]
    assert d[rec] == 0x0D and struct.unpack_from("<I", d, rec + 8)[0] == elem_id, f"ani.sty {which} record not found"
    loops, mark = struct.unpack_from("<HH", d, off - 4)
    assert 1 <= loops <= 10 and mark == 0xFFFF, f"ani.sty {which} time field layout differs"
    return ent_off, off


def _update_sty_page_crcs(d: bytearray, ent_off: int) -> None:
    page_off, page_size, reloc_off, reloc_size = struct.unpack_from("<IIIH", d, ent_off)
    page_crc = jl_unpack.crc16_xmodem(bytes(d[page_off : page_off + page_size]), 0)
    reloc_crc = jl_unpack.crc16_xmodem(bytes(d[reloc_off : reloc_off + reloc_size]), 0)
    ent_crc = jl_unpack.crc16_xmodem(bytes(d[ent_off : ent_off + 14]), 0)
    struct.pack_into("<HHH", d, ent_off + 0x0E, page_crc, reloc_crc, ent_crc)


def ani_time(path: str, which: str) -> int:
    """Total screen time: loops * period."""
    d = open(path, "rb").read()
    _, off = _ani_check(d, which)
    return struct.unpack_from("<H", d, off - 4)[0] * struct.unpack_from("<I", d, off)[0]


def set_ani_time(path: str, which: str, ms: int) -> tuple[int, int]:
    """Set the screen duration (loops=1, period=ms) and update the ani.sty page CRC16s."""
    if not (1000 <= ms <= 15000):
        raise SystemExit(f"{which} screen time {ms} ms outside the sane range 1000..15000")
    loops, period = 1, ms
    d = bytearray(open(path, "rb").read())
    ent_off, off = _ani_check(d, which)
    struct.pack_into("<H", d, off - 4, loops)
    struct.pack_into("<I", d, off, period)
    _update_sty_page_crcs(d, ent_off)
    open(path, "wb").write(bytes(d))
    return loops, period


def load_pcm(path: str, start: float | None, end: float | None, fade_ms: int, gain_db: float,
             raw: bool = False) -> list[int]:
    """Decode any audio file to 8 kHz mono s16 with trimming, small-speaker EQ and limiting."""
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    if end is not None:
        cmd += ["-to", f"{end:.3f}"]
    cmd += ["-i", path, "-vn", "-ac", "1"]
    dur = (end - start) if (start is not None and end is not None) else None
    af = ["highpass=f=250", f"lowpass=f={min(12000, int(RATE * 0.45))}", f"volume={gain_db}dB",
          "acompressor=threshold=-18dB:ratio=4:attack=5:release=80:makeup=6dB",
          "alimiter=limit=0.9:level=disabled"]
    if fade_ms:
        af.append(f"afade=t=in:d=0.005")
        if dur:
            af.append(f"afade=t=out:st={max(0.0, dur - fade_ms / 1000):.3f}:d={fade_ms / 1000:.3f}")
    if raw:
        # as-is: only the mono downmix and resample the camera requires, plus a fade-out when the clip is
        # cut short with --end (avoids a click at the cut)
        af = []
        if end is not None and fade_ms and dur:
            af.append(f"afade=t=out:st={max(0.0, dur - fade_ms / 1000):.3f}:d={fade_ms / 1000:.3f}")
    if af:
        cmd += ["-af", ",".join(af)]
    cmd += ["-ar", str(RATE), "-f", "s16le", "-acodec", "pcm_s16le", "-"]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    return list(struct.unpack(f"<{len(raw) // 2}h", raw))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-flash", required=True)
    ap.add_argument("--unpacked-dir", default="work/unpacked")
    ap.add_argument("--set", action="append", default=[], metavar="CLIP=AUDIOFILE",
                    help="e.g. poweron.adp=/path/to/startup.mp3 (repeatable)")
    ap.add_argument("--start", type=float, default=None, help="trim start (s) of the input audio")
    ap.add_argument("--end", type=float, default=None, help="trim end (s) of the input audio")
    ap.add_argument("--fade-ms", type=int, default=40)
    ap.add_argument("--gain-db", type=float, default=0.0)
    ap.add_argument("--rate", type=int, default=8000,
                    help="encode rate for poweron/poweroff.adp; must equal the firmware player rate "
                         "(jl_sdram_patch.py --sound-hz, 8000 on stock). olight.adp always stays 8000.")
    ap.add_argument("--raw", action="store_true", help="no EQ, gain, compression, limiting or fades")
    ap.add_argument("--shrink-unused", action="store_true", help="replace the 10 never-played clips with 64 B of silence")
    ap.add_argument("--boot-screen-ms", type=int, default=None,
                    help="boot logo time in ani.sty (stock 4000); the startup sound gets this minus ~300 ms. "
                         "Over 4000 it is shown as repeats of <= 4000 ms (e.g. 6500 = 2 x 3250)")
    ap.add_argument("--off-screen-ms", type=int, default=None,
                    help="power-off screen time in ani.sty (stock 2000); limits the shutdown sound")
    ap.add_argument("--out-flash", required=True)
    ap.add_argument("--out-wav-dir", default="work/boot_assets", help="save a WAV preview of each new clip here")
    a = ap.parse_args()

    global RATE
    RATE = a.rate
    check_tables_against_firmware(os.path.join(a.unpacked_dir, "sdram_04000000.bin"))
    base = open(a.base_flash, "rb").read()
    assert len(base) == 0x200000
    manifest = json.load(open(os.path.join(a.unpacked_dir, "manifest.json")))
    fa = next(f for f in manifest["files"] if f["name"] == "audlogo.res")
    aud_off, aud_size, aud_crc = fa["offset"], fa["size"], fa["data_crc"]
    assert aud_off == AUDLOGO_START
    entries = list(fa["respack"]["files"])
    names = {e["name"] for e in entries}

    # Start from the files currently in the base image's audlogo.res (not stock), so earlier
    # resource changes are preserved.
    with tempfile.TemporaryDirectory() as td:
        cur_dir = os.path.join(td, "cur")
        os.makedirs(cur_dir)
        cur = jl_unpack.unpack_respack(base[aud_off:aud_off + aud_size])
        assert cur["header_crc_ok"] and cur["list_crc_ok"], "base audlogo.res header/list CRC bad"
        cur_names = set()
        for e in cur["entries"]:
            assert e["data_crc_ok"], f"base audlogo.res entry {e['name']} CRC bad"
            open(os.path.join(cur_dir, e["name"]), "wb").write(e["data"])
            cur_names.add(e["name"])
        if cur_names != names:
            raise SystemExit(f"base audlogo.res files {sorted(cur_names)} differ from the stock list; "
                             "this tool only replaces clips in a stock-layout audlogo.res")

        for spec in a.set:
            clip, src = spec.split("=", 1)
            src = os.path.expanduser(src)
            if clip not in ("poweron.adp", "poweroff.adp") and RATE != 8000:
                raise SystemExit(f"{clip} is played by a fixed 8 kHz player; only poweron/poweroff follow --rate")
            if clip not in names:
                raise SystemExit(f"unknown clip {clip}; have {sorted(names)}")
            pcm = load_pcm(src, a.start, a.end, a.fade_ms, a.gain_db, a.raw)
            adp = adpcm_encode(pcm)
            back = adpcm_decode(adp)[:len(pcm)]
            sig = sum(x * x for x in pcm) / len(pcm)
            err = sum((x - y) ** 2 for x, y in zip(pcm, back)) / len(pcm)
            snr = 10 * __import__("math").log10(sig / err) if err else 99.0
            rms = (sig ** 0.5)
            peak = max(abs(x) for x in pcm)
            print(f"  {clip}: {len(pcm) / RATE:.2f} s, {len(adp):,} B, peak {peak}, rms {rms:.0f}, ADPCM round-trip SNR {snr:.1f} dB")
            boot_ms = a.boot_screen_ms or ani_time(os.path.join(cur_dir, "ani.sty"), "boot")
            off_ms = a.off_screen_ms or ani_time(os.path.join(cur_dir, "ani.sty"), "off")
            if clip == "poweron.adp" and len(pcm) / RATE > (boot_ms - 300) / 1000:
                print(f"  WARNING: longer than ~{(boot_ms - 300) / 1000:.1f} s; the end will be cut when the boot screen closes")
            if clip == "poweroff.adp" and len(pcm) / RATE > off_ms / 1000:
                print(f"  WARNING: longer than ~{off_ms / 1000:.1f} s; the end will be cut when the power-off screen closes")
            open(os.path.join(cur_dir, clip), "wb").write(adp)
            if a.out_wav_dir:
                os.makedirs(a.out_wav_dir, exist_ok=True)
                import wave
                w = wave.open(os.path.join(a.out_wav_dir, clip.replace(".adp", "_new.wav")), "wb")
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
                w.writeframes(struct.pack(f"<{len(back)}h", *back))
                w.close()

        for which, ms in (("boot", a.boot_screen_ms), ("off", a.off_screen_ms)):
            if ms is not None:
                loops, period = set_ani_time(os.path.join(cur_dir, "ani.sty"), which, ms)
                print(f"  ani.sty {which} screen time -> {ms} ms ({loops} x {period} ms)")

        if a.shrink_unused:
            for n in sorted(names - USED_CLIPS):
                if n.endswith(".adp"):
                    open(os.path.join(cur_dir, n), "wb").write(b"\x00" * 64)

        raw, _ = jl_repack.pack_respack(cur_dir, entries)
        print(f"  audlogo.res packed: {len(raw):,} B (slot {aud_size:,} B, headroom {aud_size - len(raw):,} B)")
        if len(raw) == aud_size and jl_unpack.crc16_xmodem(raw, 0) == aud_crc:
            new_aud = raw  # already exact (e.g. nothing changed)
        else:
            if len(raw) + 2 > aud_size:
                raise SystemExit("audlogo.res is full (stock has no slack): add --shrink-unused to free space")
            new_aud = force_crc16_tail(raw, aud_size, aud_crc)

    img = bytearray(base)
    img[aud_off:aud_off + aud_size] = new_aud
    img = bytes(img)
    assert img[:aud_off] == base[:aud_off] and img[aud_off + aud_size:] == base[aud_off + aud_size:]
    changed = [s for s in range(0, len(img), SECTOR) if img[s:s + SECTOR] != base[s:s + SECTOR]]
    assert all(AUDLOGO_START <= s < AUDLOGO_END for s in changed)
    print(f"  changed sectors: {len(changed)} (all inside audlogo.res)")
    jl_repack.verify_image(img)
    open(a.out_flash, "wb").write(img)
    print(f"Wrote {a.out_flash}  SHA-256 {hashlib.sha256(img).hexdigest()}")


if __name__ == "__main__":
    main()
