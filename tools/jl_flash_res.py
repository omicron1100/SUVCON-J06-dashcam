#!/usr/bin/env python3
"""
Write ONLY the resource partitions (res.res / audlogo.res) of the SUVCON dash cam's SPI NOR
over the running app's USB mass-storage UBOOT2.00 vendor protocol.

Safety rails
  * Hard address window: 0x08f000 .. 0x147000 (res.res + audlogo.res). uboot.boot, the SYDFS
    directory (sector 0), ver.bin, cmd_zone and sdram.apu can never be erased or written.
  * The target image must equal the LIVE flash everywhere outside that window (read back over
    USB first), so the image cannot silently depend on directory/CRC changes.
  * Only differing 4 KiB sectors are touched; each live sector is backed up to disk before
    erasing, then erased (FB 01), written (FB 04), and read back (FD 05) until it matches.
  * Default is a dry run. Pass --write to actually program flash.

Protocol (decoded from vendor SCSI handler @0x040393d0 in sdram_04000000.bin):
  FB 01 AA AA AA AA            -> 16B data-in status, byte[2] == 0 on success (erase 4 KiB)
  FB 04 AA AA AA AA LL LL      -> data-out LLLL bytes, programmed at AAAAAAAA
  FD 05 AA AA AA AA LL LL      -> data-in LLLL bytes read from flash
  FC 0A                        -> 16B: selects the online flash device; required before FD 05 / FB xx
  (first FBxx command unlocks flash write-protect: dev_ioctl(spiflash, 0xd, 0))

  sudo python3 -I tools/jl_flash_res.py --image work/mod/flash_menu_font.bin            # dry run
  sudo python3 -I tools/jl_flash_res.py --image work/mod/flash_menu_font.bin --write
"""
import argparse
import ctypes
import errno
import fcntl
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_flash_backup as fb  # noqa: E402

SECTOR = 0x1000
WIN_START, WIN_END = 0x08F000, 0x147000      # res.res .. end of audlogo.res
FW_END = 0x147000                            # end of SYDFS image (__zone2.zon); beyond = VM settings / free
FLASH_SIZE = 0x200000
CHUNK = 512
SG_DXFER_TO_DEV = -2


class FlashScsi:
    def __init__(self, path):
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        except OSError as e:
            # Camera may report write-protect (kernel marks the disk ro). Vendor commands go
            # through SG_IO, which root (CAP_SYS_RAWIO) may send on a read-only handle.
            if e.errno != errno.EROFS:
                raise
            self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)

    def close(self):
        os.close(self.fd)

    def _sg(self, direction, cdb, out_data, in_len, timeout_ms=20000):
        cdb_buf = ctypes.create_string_buffer(cdb, len(cdb))
        n = len(out_data) if out_data is not None else in_len
        data_buf = ctypes.create_string_buffer(out_data, n) if out_data is not None else ctypes.create_string_buffer(n)
        sense = ctypes.create_string_buffer(32)
        h = fb.SgIoHdr()
        h.interface_id = ord("S")
        h.dxfer_direction = direction
        h.cmd_len = len(cdb)
        h.mx_sb_len = len(sense)
        h.dxfer_len = n
        h.dxferp = ctypes.addressof(data_buf)
        h.cmdp = ctypes.addressof(cdb_buf)
        h.sbp = ctypes.addressof(sense)
        h.timeout = timeout_ms
        fcntl.ioctl(self.fd, fb.SG_IO, h)
        if (h.info & 1) or h.status or h.host_status or h.driver_status:
            raise fb.ScsiError(f"cdb={cdb.hex(' ')} status=0x{h.status:02x} host=0x{h.host_status:x} "
                               f"driver=0x{h.driver_status:x} sense={sense.raw[:h.sb_len_wr].hex(' ')}")
        return data_buf.raw[: n - h.resid] if out_data is None else b""

    @staticmethod
    def cdb(cmd16: int, args: bytes) -> bytes:
        c = cmd16.to_bytes(2, "big") + args
        return c + b"\xff" * (16 - len(c))

    @staticmethod
    def _check_window(addr, size):
        if not (WIN_START <= addr and addr + size <= WIN_END):
            raise PermissionError(f"refusing flash modify outside resource window: {addr:#x}+{size:#x}")

    def inquiry(self):
        d = self._sg(fb.SG_DXFER_FROM_DEV, bytes([0x12, 0, 0, 0, 36, 0]), None, 36)
        return d[8:16].decode(errors="replace").strip(), d[16:32].decode(errors="replace").strip()

    def online_device(self):
        """FC 0A: selects/reports the online memory device. Must precede FD 05 / FB xx, otherwise the
        handler has no flash device bound and FD 05 returns a stale buffer."""
        r = self._sg(fb.SG_DXFER_FROM_DEV, self.cdb(0xFC0A, b""), None, 16)
        if r[:2] != b"\xfc\x0a" or r[2] not in fb.NOR_TYPES:
            raise fb.ScsiError(f"FC 0A unexpected response {r.hex(' ')}")
        return r

    def read(self, addr, size):
        out = bytearray()
        while size:
            n = min(size, CHUNK)
            out += self._sg(fb.SG_DXFER_FROM_DEV, self.cdb(0xFD05, addr.to_bytes(4, "big") + n.to_bytes(2, "big")), None, n)
            addr += n
            size -= n
        return bytes(out)

    def erase_sector(self, addr):
        assert addr % SECTOR == 0
        self._check_window(addr, SECTOR)
        st = self._sg(fb.SG_DXFER_FROM_DEV, self.cdb(0xFB01, addr.to_bytes(4, "big")), None, 16)
        if len(st) < 3 or st[0] != 0xFB or st[1] != 0x01 or st[2] != 0:
            raise fb.ScsiError(f"erase {addr:#x} failed, status {st.hex(' ')}")

    def write(self, addr, data):
        self._check_window(addr, len(data))
        for o in range(0, len(data), CHUNK):
            chunk = data[o:o + CHUNK]
            a = addr + o
            self._sg(SG_DXFER_TO_DEV, self.cdb(0xFB04, a.to_bytes(4, "big") + len(chunk).to_bytes(2, "big")), chunk, 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--image", required=True, help="full 2 MiB target flash image")
    ap.add_argument("--device", default=None, help="/dev/sdX of the camera (auto-detected)")
    ap.add_argument("--backup-dir", default="dumps/res_sector_backups")
    ap.add_argument("--write", action="store_true", help="actually erase/program (default: dry run)")
    a = ap.parse_args()

    img = open(a.image, "rb").read()
    assert len(img) == FLASH_SIZE, f"image must be {FLASH_SIZE:#x} bytes"

    dev_path = a.device
    if dev_path is None:
        cams = [c for c in fb.find_camera_disks() if c["match"]]
        if len(cams) != 1:
            sys.exit(f"expected exactly one camera in mass-storage mode, found: {fb.find_camera_disks()}")
        dev_path = cams[0]["block"]
    dev = FlashScsi(dev_path)
    try:
        print(f"device {dev_path}: {dev.inquiry()}")
        print(f"online device (FC 0A): {dev.online_device().hex(' ')}")
        print("reading live flash ...")
        t0 = time.time()
        live = dev.read(0, FLASH_SIZE)
        print(f"  {len(live)} B in {time.time() - t0:.1f}s")
        # Sanity: FD 05 must return real flash. If the vendor handler is in a bad state (e.g. RAM UX-bridge
        # re-entered MSD) every read returns the same stale buffer - never write in that state.
        probes = {live[a:a + 512] for a in (0x0, 0x1000, 0x15000, 0x8F000, 0x109000)}
        if len(probes) < 5 or live[0:SECTOR] != img[0:SECTOR]:
            sys.exit("ABORT: flash reads look invalid (identical data at different addresses, or SYDFS sector 0 "
                     "differs). Power-cycle the camera (clears RAM patches), enter Mass Storage, and retry.")
        # Firmware area outside the window must match exactly. Past FW_END lives the VM settings store,
        # which the camera rewrites itself, so it is reported but never compared or written.
        bad = [s for s in range(0, FW_END, SECTOR)
               if not (WIN_START <= s < WIN_END) and live[s:s + SECTOR] != img[s:s + SECTOR]]
        if bad:
            sys.exit(f"ABORT: image differs from live flash outside resource window at {[hex(s) for s in bad[:8]]}")
        vm = [s for s in range(FW_END, FLASH_SIZE, SECTOR) if live[s:s + SECTOR] != img[s:s + SECTOR]]
        print(f"firmware area outside window: identical; VM/settings sectors differing from image (ignored): {len(vm)}")
        todo = [s for s in range(WIN_START, WIN_END, SECTOR) if live[s:s + SECTOR] != img[s:s + SECTOR]]
        print(f"sectors to program: {len(todo)}" + (f" ({todo[0]:#x}..{todo[-1] + SECTOR:#x})" if todo else ""))
        if not todo:
            print("flash already matches image")
            return
        if not a.write:
            print("dry run - pass --write to program")
            return

        os.makedirs(a.backup_dir, exist_ok=True)
        bk = os.path.join(a.backup_dir, f"live_{time.strftime('%Y%m%d-%H%M%S')}_{WIN_START:06x}-{WIN_END:06x}.bin")
        open(bk, "wb").write(live[WIN_START:WIN_END])
        print(f"backed up live resource window -> {bk}")

        for i, s in enumerate(todo):
            want = img[s:s + SECTOR]
            for attempt in range(3):
                dev.erase_sector(s)
                if want != b"\xff" * SECTOR:
                    dev.write(s, want)
                if dev.read(s, SECTOR) == want:
                    break
                print(f"  sector {s:#x}: verify mismatch, retry {attempt + 1}")
            else:
                sys.exit(f"FAILED to program sector {s:#x}; backup in {bk}")
            print(f"  [{i + 1}/{len(todo)}] {s:#x} ok", flush=True)

        final = dev.read(WIN_START, WIN_END - WIN_START)
        assert final == img[WIN_START:WIN_END], "final verify mismatch!"
        print("DONE: resource window verified. Power-cycle the camera to load the new resources.")
    finally:
        dev.close()


if __name__ == "__main__":
    main()
