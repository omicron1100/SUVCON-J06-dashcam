#!/usr/bin/env python3
"""
Read-only SPI flash backup for JieLi DV-series (AC5xxx, e.g. AC57 / "DV17") cameras over USB.

DVxx firmware runs from SDRAM and serves JieLi's "UBOOT2.00"-style vendor SCSI protocol itself
on its USB mass-storage interface (see kagaimiq/jl-uboot-tool: docs/how-to-enter-uboot.md and
docs/usb-loader-v2.md). This tool uses ONLY these commands:

    0x12     INQUIRY                (standard SCSI)
    FC 0A    Get online device      (memory type + JEDEC ID)
    FC 14    Get USB buffer size
    FD 05    Read flash

Every vendor command goes through an allow-list check before it reaches the kernel, and only
device-to-host (read) transfers are implemented, so erase (FB00/01/02), write (FB04/06),
jump (FB08), run-app/reset (FC0C), set-flash-cmd (FC0D) and write-key (FC12 - irreversible
eFuse burn) cannot be sent by this program.

Must run as root: SG_IO with vendor opcodes needs CAP_SYS_RAWIO.
Usage:  sudo python3 -I jl_flash_backup.py --out-dir DIR [--probe-only]
        python3 -I jl_flash_backup.py --list        (no root needed; sysfs only)
"""

import argparse
import ctypes
import datetime as dt
import fcntl
import hashlib
import json
import os
import sys
import time

# ----------------------------------------------------------------------------- safety rails

ALLOWED_VENDOR_CMDS = {
    0xFC0A: "GET_ONLINE_DEVICE",
    0xFC14: "GET_USB_BUFFER_SIZE",
    0xFD05: "READ_FLASH",
}
EXPECTED_USB_IDS = {("1224", "2725"), ("1224", "2825")}  # MSD (2725) & Composite MSD+UVC (2825)
MAX_FLASH_SIZE = 32 * 1024 * 1024            # refuse to believe anything bigger
NOR_TYPES = {0x03: "SPI0 NOR", 0x16: "SPI1 NOR"}
DEVTYPE_NAMES = {0x00: "none", 0x01: "SDRAM", 0x02: "SD card", 0x03: "SPI0 NOR", 0x04: "SPI0 NAND",
                 0x05: "OTP", 0x10: "SD card", 0x11: "SD card", 0x12: "SD card", 0x16: "SPI1 NOR",
                 0x17: "SPI1 NAND"}
JEDEC_MFR = {0xEF: "Winbond", 0xC8: "GigaDevice", 0x20: "XMC/Micron", 0x68: "Boya", 0x0B: "XTX",
             0x5E: "Zbit", 0x85: "Puya", 0xA1: "Fudan", 0x1C: "EON", 0xC2: "Macronix", 0x9D: "ISSI",
             0xBA: "Zetta", 0x25: "Zbit(alt)", 0xE0: "Paragon", 0x46: "XTX(alt)", 0x8C: "ESMT",
             0xF8: "Fidelix", 0x01: "Spansion", 0x52: "Alliance"}

# ----------------------------------------------------------------------------- SG_IO (read-only)


class SgIoHdr(ctypes.Structure):
    _fields_ = [
        ("interface_id", ctypes.c_int), ("dxfer_direction", ctypes.c_int),
        ("cmd_len", ctypes.c_ubyte), ("mx_sb_len", ctypes.c_ubyte),
        ("iovec_count", ctypes.c_ushort), ("dxfer_len", ctypes.c_uint),
        ("dxferp", ctypes.c_void_p), ("cmdp", ctypes.c_void_p), ("sbp", ctypes.c_void_p),
        ("timeout", ctypes.c_uint), ("flags", ctypes.c_uint), ("pack_id", ctypes.c_int),
        ("usr_ptr", ctypes.c_void_p), ("status", ctypes.c_ubyte), ("masked_status", ctypes.c_ubyte),
        ("msg_status", ctypes.c_ubyte), ("sb_len_wr", ctypes.c_ubyte),
        ("host_status", ctypes.c_ushort), ("driver_status", ctypes.c_ushort),
        ("resid", ctypes.c_int), ("duration", ctypes.c_uint), ("info", ctypes.c_uint),
    ]


SG_IO = 0x2285
SG_DXFER_FROM_DEV = -3


class ScsiError(Exception):
    pass


class ReadOnlyScsi:
    """SG_IO wrapper that can only move data device->host."""

    def __init__(self, path):
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)

    def close(self):
        os.close(self.fd)

    def _xfer_in(self, cdb: bytes, length: int, timeout_ms=10000) -> bytes:
        cdb_buf = ctypes.create_string_buffer(cdb, len(cdb))
        data_buf = ctypes.create_string_buffer(length)
        sense = ctypes.create_string_buffer(32)
        h = SgIoHdr()
        h.interface_id = ord("S")
        h.dxfer_direction = SG_DXFER_FROM_DEV
        h.cmd_len = len(cdb)
        h.mx_sb_len = len(sense)
        h.dxfer_len = length
        h.dxferp = ctypes.addressof(data_buf)
        h.cmdp = ctypes.addressof(cdb_buf)
        h.sbp = ctypes.addressof(sense)
        h.timeout = timeout_ms
        fcntl.ioctl(self.fd, SG_IO, h)
        if (h.info & 1) or h.status or h.host_status or h.driver_status:
            raise ScsiError(
                f"cdb={cdb.hex(' ')} status=0x{h.status:02x} host=0x{h.host_status:x} "
                f"driver=0x{h.driver_status:x} sense={sense.raw[:h.sb_len_wr].hex(' ')}")
        got = length - h.resid
        return data_buf.raw[:got]

    def inquiry(self):
        d = self._xfer_in(bytes([0x12, 0, 0, 0, 36, 0]), 36)
        return (d[8:16].decode("ascii", "replace").strip(),
                d[16:32].decode("ascii", "replace").strip(),
                d[32:36].decode("ascii", "replace").strip(), d)

    def vendor_in(self, cmd16: int, args: bytes, length: int) -> bytes:
        if cmd16 not in ALLOWED_VENDOR_CMDS:                      # the hard safety rail
            raise PermissionError(f"vendor command 0x{cmd16:04X} is not on the read-only allow-list")
        if len(args) > 14:
            raise ValueError("too many argument bytes")
        cdb = cmd16.to_bytes(2, "big") + args
        cdb += b"\xff" * (16 - len(cdb))                       # JieLi tools pad CDBs with 0xFF
        return self._xfer_in(cdb, length)

    # --- the three vendor operations we allow ---
    def online_device(self):
        raw = self.vendor_in(0xFC0A, b"", 16)
        return raw

    def usb_buffer_size(self):
        raw = self.vendor_in(0xFC14, b"", 16)
        return raw

    def read_flash(self, addr: int, size: int) -> bytes:
        if not (0 <= addr < MAX_FLASH_SIZE) or not (0 < size <= 0xFFFF):
            raise ValueError(f"refusing read addr=0x{addr:x} size=0x{size:x}")
        return self.vendor_in(0xFD05, addr.to_bytes(4, "big") + size.to_bytes(2, "big"), size)

# ----------------------------------------------------------------------------- device discovery


def find_camera_disks():
    found = []
    for blk in sorted(os.listdir("/sys/block")):
        if not blk.startswith("sd"):
            continue
        dev = os.path.realpath(f"/sys/block/{blk}/device")
        try:
            vendor = open(f"{dev}/vendor").read().strip()
            model = open(f"{dev}/model").read().strip()
        except OSError:
            continue
        usb = dev
        while usb != "/" and not os.path.exists(os.path.join(usb, "idVendor")):
            usb = os.path.dirname(usb)
        if usb == "/":
            continue
        vid = open(os.path.join(usb, "idVendor")).read().strip()
        pid = open(os.path.join(usb, "idProduct")).read().strip()
        found.append({"block": f"/dev/{blk}", "vendor": vendor, "model": model,
                      "usb": f"{vid}:{pid}", "usb_path": os.path.basename(usb),
                      "match": (vid, pid) in EXPECTED_USB_IDS and model.startswith("DEVICE")})
    return found


def is_mounted(block):
    with open("/proc/mounts") as f:
        return any(line.split()[0].startswith(block) for line in f)

# ----------------------------------------------------------------------------- helpers


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def decode_jedec(idbytes: bytes):
    """Return (manufacturer, memtype, capacity_code, size_bytes, ordering) or None."""
    # Documented layout: little-endian u32 with the JEDEC ID in bits 31..8 ("Read ID" = id >> 8),
    # i.e. bytes [x, cap, type, mfr]. Try that first, then the other plausible layouts.
    cands = []
    for order, b in (("bits31..8 LE (documented)", idbytes[1:4][::-1]),
                     ("bits23..0 LE", idbytes[0:3][::-1]),
                     ("bytes0..2 as-is", idbytes[0:3]),
                     ("bytes1..3 as-is", idbytes[1:4])):
        mfr, typ, cap = b[0], b[1], b[2]
        if mfr in JEDEC_MFR and 0x10 <= cap <= 0x19:
            cands.append((mfr, typ, cap, 1 << cap, order))
    for c in cands:
        log(f"  JEDEC candidate ({c[4]}): mfr 0x{c[0]:02X} type 0x{c[1]:02X} cap 0x{c[2]:02X}")
    return cands[0] if cands else None


def read_range(dev, start, length, chunk, label, retries=3):
    out = bytearray()
    addr, end, t0, last = start, start + length, time.time(), 0
    while addr < end:
        n = min(chunk, end - addr)
        for attempt in range(retries):
            try:
                d = dev.read_flash(addr, n)
                if len(d) != n:
                    raise ScsiError(f"short read {len(d)}/{n} at 0x{addr:x}")
                break
            except ScsiError as e:
                if attempt == retries - 1:
                    raise
                log(f"  retry {attempt + 1} at 0x{addr:x}: {e}")
                time.sleep(0.2)
        out += d
        addr += n
        if time.time() - last > 2:
            done = addr - start
            log(f"  [{label}] {done / 1048576:6.2f} / {length / 1048576:.2f} MiB "
                f"({done / max(time.time() - t0, 1e-6) / 1024:.0f} KiB/s)")
            last = time.time()
    return bytes(out)


def chown_to_invoker(path):
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if uid and gid:
        os.chown(path, int(uid), int(gid))

# ----------------------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--out-dir", default=".")
    ap.add_argument("--list", action="store_true", help="list candidate disks (no root needed)")
    ap.add_argument("--probe-only", action="store_true", help="identify flash, read 4 KiB, stop")
    ap.add_argument("--wait", type=int, default=180, help="seconds to wait for the camera")
    ap.add_argument("--passes", type=int, default=2, help="full reads to compare (>=2 recommended)")
    a = ap.parse_args()

    if a.list:
        for d in find_camera_disks():
            print(d)
        return 0

    if os.geteuid() != 0:
        log("must run as root (vendor SCSI opcodes need CAP_SYS_RAWIO)")
        return 1

    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    report = {"started": ts, "tool": os.path.basename(__file__), "allowed": ALLOWED_VENDOR_CMDS}

    # 1. find the camera (mass-storage mode only)
    deadline = time.time() + a.wait
    while True:
        cams = [d for d in find_camera_disks() if d["match"]]
        if cams:
            break
        if time.time() > deadline:
            log("camera in Mass Storage mode (1224:2725) not found")
            return 3
        log("waiting for the camera in Mass Storage mode (USB 1224:2725)...")
        time.sleep(3)
    if len(cams) != 1:
        log(f"expected exactly one camera, found {cams}")
        return 3
    cam = cams[0]
    report["device"] = cam
    log(f"camera: {cam}")
    if is_mounted(cam["block"]):
        log(f"{cam['block']} is mounted - unmount it first")
        return 3

    dev = ReadOnlyScsi(cam["block"])
    try:
        # 2. standard INQUIRY
        ven, prod, rev, raw_inq = dev.inquiry()
        report["inquiry"] = {"vendor": ven, "product": prod, "rev": rev, "raw": raw_inq.hex()}
        log(f"INQUIRY: '{ven}' '{prod}' '{rev}'")
        if not prod.startswith(("DEVICE", "UBOOT", "UDISK")):
            log("unexpected product string - stopping")
            return 4

        # 3. FC 0A - which memory is 'online' and its ID
        try:
            raw = dev.online_device()
        except ScsiError as e:
            report["online_device_error"] = str(e)
            log(f"FC 0A not accepted by firmware: {e}")
            log("=> this firmware does not expose the JieLi flash protocol on this interface.")
            return 5
        report["online_device_raw"] = raw.hex()
        log(f"FC 0A raw response: {raw.hex(' ')}")
        if raw[0:2] != b"\xfc\x0a":
            log("response does not echo FC 0A - protocol mismatch, stopping")
            return 5
        mtype, idbytes = raw[2], raw[4:8]
        report["memory_type"] = {"code": mtype, "name": DEVTYPE_NAMES.get(mtype, "?")}
        log(f"online memory: type 0x{mtype:02x} ({DEVTYPE_NAMES.get(mtype, '?')}), id bytes {idbytes.hex(' ')}")
        if mtype not in NOR_TYPES:
            log("online memory is not SPI NOR flash - stopping rather than reading something else")
            return 6
        jd = decode_jedec(idbytes)
        if not jd:
            log("could not decode a plausible JEDEC ID - stopping")
            return 6
        mfr, typ, cap, size, order = jd
        report["jedec"] = {"manufacturer": f"0x{mfr:02X} {JEDEC_MFR.get(mfr)}", "type": f"0x{typ:02X}",
                           "capacity_code": f"0x{cap:02X}", "size": size, "byte_order": order}
        log(f"JEDEC: {JEDEC_MFR.get(mfr)} 0x{mfr:02X} type 0x{typ:02X} cap 0x{cap:02X} -> {size // 1024} KiB ({order})")
        if size > MAX_FLASH_SIZE:
            log("flash size implausible - stopping")
            return 6

        # 4. FC 14 - transfer size
        chunk = 512
        try:
            raw14 = dev.usb_buffer_size()
            report["usb_buffer_raw"] = raw14.hex()
            if raw14[0:2] == b"\xfc\x14":
                bs = int.from_bytes(raw14[2:6], "big")
                log(f"FC 14 buffer size: {bs}")
                if 512 <= bs <= 0x10000:
                    chunk = min(bs, 0x8000) // 512 * 512
            else:
                log(f"FC 14 odd response {raw14.hex(' ')}; using 512-byte reads")
        except ScsiError as e:
            report["usb_buffer_error"] = str(e)
            log(f"FC 14 not supported ({e}); using 512-byte reads")
        report["chunk"] = chunk

        # 5. first 4 KiB + sanity checks
        head = read_range(dev, 0, 4096, min(chunk, 4096), "head")
        report["head_hex"] = head[:256].hex()
        uniq = len(set(head))
        log(f"first 64 bytes: {head[:64].hex(' ')}")
        log(f"distinct byte values in first 4 KiB: {uniq}")
        if uniq < 4:
            log("first 4 KiB is (nearly) constant - reads look bogus, stopping")
            return 7
        # wrap-around check: flash addresses wrap at the chip size
        for probe_addr, key in ((size, "wrap_at_size"), (size // 2, "wrap_at_half_size")):
            if probe_addr >= MAX_FLASH_SIZE:
                continue
            try:
                same = dev.read_flash(probe_addr, 512) == head[:512]
                report[key] = same
                log(f"read at 0x{probe_addr:x} {'==' if same else '!='} read at 0 ({key})")
            except ScsiError as e:
                report[key + "_error"] = str(e)
                log(f"{key} read failed (not fatal): {e}")
        if report.get("wrap_at_half_size"):
            log("WARNING: data repeats at half the decoded size - the chip may be smaller than decoded")

        if a.probe_only:
            log("probe-only: done")
            return 0

        # 6. full dump, N passes, compare
        hashes, first = [], None
        for p in range(a.passes):
            log(f"pass {p + 1}/{a.passes}: reading {size // 1024} KiB in {chunk}-byte chunks")
            t0 = time.time()
            img = read_range(dev, 0, size, chunk, f"pass {p + 1}")
            h = hashlib.sha256(img).hexdigest()
            hashes.append(h)
            log(f"pass {p + 1}: sha256 {h}  ({time.time() - t0:.1f}s)")
            if first is None:
                first = img
            elif img != first:
                diff = [i for i in range(0, size, 4096) if img[i:i + 4096] != first[i:i + 4096]]
                report["mismatch_4k_blocks"] = [hex(x) for x in diff[:64]]
                log(f"MISMATCH between passes in {len(diff)} 4K blocks, e.g. {report['mismatch_4k_blocks'][:8]}")
        report["sha256_passes"] = hashes
        consistent = len(set(hashes)) == 1
        report["consistent"] = consistent

        blocks = [first[i:i + 4096] for i in range(0, size, 4096)]
        report["distinct_4k_blocks"] = len(set(blocks))
        report["erased_4k_blocks"] = sum(1 for b in blocks if b == b"\xff" * 4096)
        log(f"distinct 4K blocks: {report['distinct_4k_blocks']} / {len(blocks)}, "
            f"erased (0xFF) blocks: {report['erased_4k_blocks']}")

        os.makedirs(a.out_dir, exist_ok=True)
        tag = f"{ts}_{mfr:02X}{typ:02X}{cap:02X}"
        name = f"flash_{tag}{'' if consistent else '_INCONSISTENT'}.bin"
        path = os.path.join(a.out_dir, name)
        with open(path, "wb") as f:
            f.write(first)
        with open(path + ".sha256", "w") as f:
            f.write(f"{hashes[0]}  {name}\n")
        report["file"] = name
        rpath = os.path.join(a.out_dir, f"backup_{ts}.json")
        with open(rpath, "w") as f:
            json.dump(report, f, indent=2, default=str)
        for p_ in (path, path + ".sha256", rpath):
            chown_to_invoker(p_)
        log(f"saved {path} ({'verified: all passes identical' if consistent else 'NOT consistent!'})")
        return 0 if consistent else 8
    finally:
        dev.close()


if __name__ == "__main__":
    sys.exit(main())
