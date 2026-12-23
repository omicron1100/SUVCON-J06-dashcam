#!/usr/bin/env python3
"""
Read-only live SDRAM probe for JieLi DV17 (AC57xx) dash cam over USB Mass Storage.

Uses ONLY device-to-host read commands on an explicit allow-list:
    0x12     INQUIRY              (standard SCSI)
    FC 0A    GET_ONLINE_DEVICE
    FC 14    GET_USB_BUFFER_SIZE
    FD 07    READ_MEMORY          (verified @ 0x040394c0 in sdram_04000000.bin)

Safety rails:
  * SG_DXFER_FROM_DEV only; no write/erase/jump/key opcodes (0xFBxx, 0xFC0C, 0xFC12) can be sent.
  * Address range locked to SDRAM (0x04000000 .. 0x05000000) so hardware SFR registers
    (which can have read-side-effects) cannot be touched accidentally.
  * Refuses to run if the camera disk is mounted (avoids racing kernel filesystem I/O).

Usage:
  python3 -I jl_ram_probe.py --self-test
  sudo python3 -I jl_ram_probe.py --probe-all --sdram-ref work/unpacked/sdram_04000000.bin
  sudo python3 -I jl_ram_probe.py --read 0x0401d23a 32
"""
import argparse
import ctypes
import fcntl
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_flash_backup as fb  # noqa: E402

ALLOWED_VENDOR_CMDS = {
    0xFC0A: "GET_ONLINE_DEVICE",
    0xFC14: "GET_USB_BUFFER_SIZE",
    0xFD07: "READ_MEMORY",
}

SDRAM_MIN = 0x04000000
SDRAM_MAX = 0x06000000  # 32 MiB SDRAM (confirmed from cmd_zone sdram_size=0x2000000)
MAX_CHUNK = 512         # conservative USB bulk chunk size


class ReadOnlyRamScsi:
    """SG_IO read-only wrapper restricted to ALLOWED_VENDOR_CMDS and SDRAM."""

    def __init__(self, path: str):
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)

    def close(self):
        os.close(self.fd)

    def _xfer_in(self, cdb: bytes, length: int, timeout_ms: int = 5000) -> bytes:
        cdb_buf = ctypes.create_string_buffer(cdb, len(cdb))
        data_buf = ctypes.create_string_buffer(length)
        sense = ctypes.create_string_buffer(32)
        h = fb.SgIoHdr()
        h.interface_id = ord("S")
        h.dxfer_direction = fb.SG_DXFER_FROM_DEV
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
        return data_buf.raw[: length - h.resid]

    @staticmethod
    def build_vendor_cdb(cmd16: int, args: bytes) -> bytes:
        if cmd16 not in ALLOWED_VENDOR_CMDS:
            raise PermissionError(f"vendor command 0x{cmd16:04X} is NOT on the read-only allow-list")
        if len(args) > 14:
            raise ValueError("too many argument bytes")
        cdb = cmd16.to_bytes(2, "big") + args
        return cdb + b"\xff" * (16 - len(cdb))

    def inquiry(self):
        d = self._xfer_in(bytes([0x12, 0, 0, 0, 36, 0]), 36)
        return (
            d[8:16].decode("ascii", "replace").strip(),
            d[16:32].decode("ascii", "replace").strip(),
            d[32:36].decode("ascii", "replace").strip(),
        )

    def vendor_in(self, cmd16: int, args: bytes, length: int) -> bytes:
        cdb = self.build_vendor_cdb(cmd16, args)
        return self._xfer_in(cdb, length)

    def read_mem(self, addr: int, size: int) -> bytes:
        if size <= 0 or size > 1024 * 1024:
            raise ValueError(f"invalid read size {size}")
        if addr < SDRAM_MIN or (addr + size) > SDRAM_MAX:
            raise PermissionError(
                f"refusing non-SDRAM read 0x{addr:08x}..0x{addr + size:08x} "
                f"(allowed 0x{SDRAM_MIN:08x}..0x{SDRAM_MAX:08x})"
            )
        out = bytearray()
        cur = addr
        rem = size
        while rem > 0:
            n = min(rem, MAX_CHUNK)
            args = cur.to_bytes(4, "big") + n.to_bytes(2, "big")
            chunk = self.vendor_in(0xFD07, args, n)
            if len(chunk) != n:
                raise fb.ScsiError(f"short READ_MEM at 0x{cur:08x}: got {len(chunk)}/{n}")
            out += chunk
            cur += n
            rem -= n
        return bytes(out)


def hexdump(data: bytes, base: int):
    for off in range(0, len(data), 16):
        c = data[off : off + 16]
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in c)
        print(f"  {base + off:08x}: {c.hex(' '):<48} {asc}")


def self_test():
    # 1. Dangerous opcodes must be blocked
    for bad in (0xFB00, 0xFB01, 0xFB02, 0xFB04, 0xFB06, 0xFB08, 0xFC0C, 0xFC12, 0xFD05):
        try:
            ReadOnlyRamScsi.build_vendor_cdb(bad, b"")
            raise AssertionError(f"0x{bad:04X} should have been blocked!")
        except PermissionError:
            pass
    # 2. CDB layout for FD 07 must match 0x040394c0 (big-endian addr @ 2..5, len @ 6..7)
    cdb = ReadOnlyRamScsi.build_vendor_cdb(0xFD07, (0x0401D23A).to_bytes(4, "big") + (32).to_bytes(2, "big"))
    assert len(cdb) == 16
    assert cdb[:8] == bytes([0xFD, 0x07, 0x04, 0x01, 0xD2, 0x3A, 0x00, 0x20])
    assert cdb[8:] == b"\xff" * 8
    # 3. SFR / non-SDRAM address rail
    dummy = object.__new__(ReadOnlyRamScsi)
    for bad_addr in (0x00000000, 0x03F82400, 0x03F02800, 0x06000000):
        try:
            dummy.read_mem(bad_addr, 16)
            raise AssertionError(f"0x{bad_addr:08x} should have been blocked!")
        except PermissionError:
            pass
    # 4. Device discovery
    disks = [d for d in fb.find_camera_disks() if d["match"]]
    print(f"SELF-TEST OK (allow-list, CDB layout, SDRAM range rail verified). Matching camera disks: {disks}")


def find_target_disk() -> str:
    # Accept both Mass Storage (1224:2725) and PC Camera composite (1224:2825), both expose DV17 DEVICE V1.00
    orig_ids = fb.EXPECTED_USB_IDS
    fb.EXPECTED_USB_IDS = {("1224", "2725"), ("1224", "2825")}
    try:
        disks = [d for d in fb.find_camera_disks() if d["match"]]
    finally:
        fb.EXPECTED_USB_IDS = orig_ids
    if not disks:
        sys.exit("No matching DV17 camera in Mass Storage / PC Camera mode (1224:2725 or 1224:2825) found.")
    if len(disks) > 1:
        sys.exit(f"Multiple matching disks found: {disks}")
    blk = disks[0]["block"]
    if fb.is_mounted(blk):
        sys.exit(f"Refusing to run while {blk} is mounted. Unmount it first.")
    return blk


def dump_live_db(dev: ReadOnlyRamScsi, ref_path: str):
    """Read the live 42-entry db_cfg bitfield straight from SDRAM and decode every setting."""
    meta = dev.read_mem(0x040CB4DC, 12)
    count, byte_len, bitbuf_ptr, schema_ptr = struct.unpack("<HHII", meta)
    print(f"\n=== Live db_cfg in SDRAM (count={count}, bytes={byte_len}, buf=0x{bitbuf_ptr:08x}, schema=0x{schema_ptr:08x}) ===")
    raw_bits = dev.read_mem(bitbuf_ptr, max(byte_len, 48))
    ref = open(ref_path, "rb").read()
    base = 0x04000000

    # Decode packed little-endian u32 bitfield (matches db_select @ 0x04005ee0)
    words = struct.unpack_from(f"<{len(raw_bits) // 4}I", raw_bits, 0)

    def read_bits(bit_off: int, width: int) -> int:
        val = 0
        got = 0
        while got < width:
            w_idx = (bit_off + got) // 32
            b_idx = (bit_off + got) % 32
            take = min(width - got, 32 - b_idx)
            part = (words[w_idx] >> b_idx) & ((1 << take) - 1)
            val |= part << got
            got += take
        return val

    bit_pos = 0
    for i in range(count):
        ptr, bits, dflt = struct.unpack_from("<III", ref, (schema_ptr - base) + i * 12)
        name = ref[ptr - base : ptr - base + 16].split(b"\0")[0].decode("ascii")
        cur = read_bits(bit_pos, bits)
        bit_pos += bits
        marker = "  <-- MODIFIED" if cur != dflt else ""
        print(f"  {name:8s} ({bits:2d}b): live={cur:<10d} (0x{cur:x})  default={dflt}{marker}")


def dump_battery(dev: ReadOnlyRamScsi):
    adc = dev.read_mem(0x040C62A8, 16)
    ch_vbg, raw_vbg = struct.unpack_from("<HH", adc, 0)
    ch_vbat, raw_vbat = struct.unpack_from("<HH", adc, 8)
    avg_blk = dev.read_mem(0x04428CD0 + 0x4C, 8)
    _, avg_vbg, avg_vbat_adc, vbat_cv = struct.unpack_from("<4H", avg_blk, 0)
    pwr = dev.read_mem(0x04428CD0 + 0x2E8, 0x20)
    bat_pct = struct.unpack_from("<I", pwr, 0x00)[0]
    chg_online = struct.unpack_from("<I", pwr, 0x10)[0]
    auto_off_en = struct.unpack_from("<I", pwr, 0x14)[0]
    chg_seen = struct.unpack_from("<I", pwr, 0x18)[0]
    ring = dev.read_mem(0x04428CD0 + 0xB8C, 40)
    samples = struct.unpack_from("<20H", ring, 0)
    nz = [s for s in samples if s > 0]
    avg_cv = sum(nz) / len(nz) if nz else 0.0
    print("\n=== Live Battery & Power Telemetry ===")
    print(f"  ADC VBG  (ch {ch_vbg:2d}): raw={raw_vbg:4d}  avg={avg_vbg:4d}")
    print(f"  ADC VBAT (ch {ch_vbat:2d}): raw={raw_vbat:4d}  avg={avg_vbat_adc:4d}")
    print(f"  Scaled VBAT      : {vbat_cv/100:.2f} V  (20-sample avg {avg_cv/100:.2f} V; low_power threshold 3.65 V / 3.20 V)")
    print(f"  Reported level   : {bat_pct}%")
    print(f"  Charger online   : {bool(chg_online)}  (seen={bool(chg_seen)}, auto_shutdown_on_unplug={bool(auto_off_en)})")
    print(f"  20-sample ring   : {[round(s/100, 2) for s in samples]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--probe-all", action="store_true", help="Verify live SDRAM code & inspect runtime state")
    ap.add_argument("--dump-db", action="store_true", help="Decode all 42 live db_cfg settings from SDRAM")
    ap.add_argument("--dump-log", action="store_true", help="Read live in-RAM SD_PRINTF log buffer (0x044341a0)")
    ap.add_argument("--battery", action="store_true", help="Read live battery ADC, voltage, and charger state")
    ap.add_argument("--sdram-ref", default="work/unpacked/sdram_04000000.bin", help="Unpacked sdram.apu for comparison")
    ap.add_argument("--read", nargs=2, metavar=("ADDR", "LEN"), help="Read LEN bytes from SDRAM ADDR (hex or dec)")
    ap.add_argument("--out", default=None, help="Optional binary output path for --read")
    a = ap.parse_args()

    if a.self_test:
        self_test()
        return

    blk = find_target_disk()
    dev = ReadOnlyRamScsi(blk)
    try:
        inq = dev.inquiry()
        print(f"Opened {blk}: INQUIRY = {inq}")
        if inq[0] != "DV17" or not inq[1].startswith("DEVICE"):
            sys.exit(f"Unexpected INQUIRY {inq}; aborting.")

        if a.read:
            addr = int(a.read[0], 0)
            length = int(a.read[1], 0)
            data = dev.read_mem(addr, length)
            if a.out:
                with open(a.out, "wb") as f:
                    f.write(data)
                print(f"Wrote {len(data)} bytes -> {a.out}")
            else:
                hexdump(data, addr)
            return

        if a.dump_db:
            dump_live_db(dev, a.sdram_ref)

        if a.dump_log:
            raw = dev.read_mem(0x044341A0, 4096)
            txt = raw.split(b"\x00", 1)[0].decode("latin-1", errors="replace")
            print("\n=== Live SD_PRINTF RAM buffer @ 0x044341a0 ===")
            print(txt.rstrip() or "(empty)")

        if a.battery:
            dump_battery(dev)

        if a.probe_all:
            ref = open(a.sdram_ref, "rb").read() if os.path.exists(a.sdram_ref) else None
            print("\n=== 1. Verify live SDRAM code vs unpacked sdram_04000000.bin ===")
            checks = [
                ("App entry @ 0x04000000", 0x04000000, 64),
                ("video_rec_get_abr @ 0x0401d23a", 0x0401D23A, 32),
                ("start_video_rec0 audio sr @ 0x0401e040", 0x0401E040, 32),
                ("db_cfg table @ 0x04095de8", 0x04095DE8, 64),
                ("Build date string @ 0x04085dc0", 0x04085DC0, 48),
            ]
            for label, addr, sz in checks:
                live = dev.read_mem(addr, sz)
                if ref is not None:
                    off = addr - 0x04000000
                    exp = ref[off : off + sz]
                    same = live == exp
                    print(f"  {label:42s}: {'MATCH (exact)' if same else 'DIFFERS!'}")
                    if not same:
                        print("    live:")
                        hexdump(live, addr)
                        print("    ref:")
                        hexdump(exp, addr)
                else:
                    print(f"  {label}:")
                    hexdump(live, addr)

            print("\n=== 2. Live runtime state structures ===")
            # SD_PRINTF flags @ 0x040c43d0
            flags = dev.read_mem(0x040C43D0, 16)
            print(f"  SD_PRINTF flags @ 0x040c43d0: {flags.hex(' ')}  (en={flags[3]}, state={flags[4]})")

            # Parsed config.bin sys_time @ 0x040c7200
            tm_raw = dev.read_mem(0x040C7200, 16)
            yr, mo, dy, hr, mn, sc = struct.unpack_from("<HBBBBB", tm_raw, 0)
            print(f"  sys_time buf    @ 0x040c7200: {tm_raw.hex(' ')}  (as y/m/d h:m:s = {yr:04d}-{mo:02d}-{dy:02d} {hr:02d}:{mn:02d}:{sc:02d})")

            # Global runtime block @ 0x04428cd0
            glob = dev.read_mem(0x04428CD0, 64)
            print("  Global block    @ 0x04428cd0:")
            hexdump(glob, 0x04428CD0)

            # Check end of unpacked image (0x040c7908) to see BSS / heap layout
            tail = dev.read_mem(0x040C7900, 64)
            print("  End of image    @ 0x040c7900:")
            hexdump(tail, 0x040C7900)
    finally:
        dev.close()


if __name__ == "__main__":
    main()
