#!/usr/bin/env python3
"""
Write ONLY the sdram.apu partition (0x015000..0x08f000) of the SUVCON dash cam's
SPI NOR flash over the running app's USB mass-storage UBOOT2.00 vendor protocol.

Safety rails
  * Hard address window: 0x015000 .. 0x08f000 (sdram.apu ONLY). Sector 0 (SYDFS
    directory), uboot.boot, ver.bin, cmd_zone, res.res, audlogo.res, and VM can
    never be erased or written by this tool.
  * Pre-flight verifies the target image's SYDFS header, uboot banks, sdram.apu
    exact size (497,266 B), exact SYDFS CRC16 (0xf089), and LZ4 decompression.
  * Reads back the entire live 2 MiB flash over USB first and verifies that every
    firmware sector outside 0x015000..0x08f000 (0x000000..0x015000 and
    0x08f000..0x147000) is BYTE-FOR-BYTE IDENTICAL to the target image.
  * Backs up the live sdram.apu region before erasing a single sector.
  * Programs only differing 4 KiB sectors (FB 01 erase -> FB 04 write -> FD 05
    read-back verify, up to 3 attempts per sector), then performs a full
    end-to-end read-back SHA-256 check of 0x015000..0x08f000 before finishing.
  * Default is a dry run. Pass --write to actually program flash.

Usage:
  sudo python3 -I tools/jl_flash_sdram.py --image work/mod/final/flash_custom_all.bin
  sudo python3 -I tools/jl_flash_sdram.py --image work/mod/final/flash_custom_all.bin --write
"""
import argparse
import ctypes
import errno
import fcntl
import hashlib
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_flash_backup as fb  # noqa: E402
import jl_repack              # noqa: E402

SECTOR = 0x1000
WIN_START, WIN_END = 0x015000, 0x08F000      # sdram.apu ONLY (122 sectors = 499,712 B)
FW_END = 0x147000                            # end of SYDFS image (__zone2.zon); beyond = VM settings / free
FLASH_SIZE = 0x200000
CHUNK = 512
SG_DXFER_TO_DEV = -2


class FlashSdramScsi:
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
            raise PermissionError(f"refusing flash modify outside sdram.apu window: {addr:#x}+{size:#x}")

    def inquiry(self):
        d = self._sg(fb.SG_DXFER_FROM_DEV, bytes([0x12, 0, 0, 0, 36, 0]), None, 36)
        return d[8:16].decode(errors="replace").strip(), d[16:32].decode(errors="replace").strip()

    def online_device(self):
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
    ap.add_argument("--backup-dir", default="dumps/sdram_sector_backups")
    ap.add_argument("--write", action="store_true", help="actually erase/program (default: dry run)")
    a = ap.parse_args()

    img = open(a.image, "rb").read()
    assert len(img) == FLASH_SIZE, f"image must be {FLASH_SIZE:#x} bytes"
    # Pre-flight verify target image CRCs + LZ4 before even opening the device
    jl_repack.verify_image(img)

    dev_path = a.device
    if dev_path is None:
        cams = [c for c in fb.find_camera_disks() if c["match"]]
        if len(cams) != 1:
            sys.exit(f"expected exactly one camera in mass-storage mode, found: {fb.find_camera_disks()}")
        dev_path = cams[0]["block"]

    dev = FlashSdramScsi(dev_path)
    try:
        print(f"device {dev_path}: {dev.inquiry()}")
        print(f"online device (FC 0A): {dev.online_device().hex(' ')}")
        print("reading live 2 MiB flash ...")
        t0 = time.time()
        live = dev.read(0, FLASH_SIZE)
        print(f"  {len(live):,} B in {time.time() - t0:.1f}s")

        # Sanity: FD 05 must return real distinct flash sectors and Sector 0 must match byte-for-byte
        probes = {live[a:a + 512] for a in (0x0, 0x1000, 0x15000, 0x8F000, 0x109000)}
        if len(probes) < 5 or live[0:SECTOR] != img[0:SECTOR]:
            sys.exit("ABORT: flash reads look invalid or SYDFS sector 0 differs. "
                     "Power-cycle the camera, enter Mass Storage cleanly, and retry.")

        # Every firmware sector outside sdram.apu (0x000000..0x015000 and 0x08f000..0x147000) MUST match live flash!
        bad = [s for s in range(0, FW_END, SECTOR)
               if not (WIN_START <= s < WIN_END) and live[s:s + SECTOR] != img[s:s + SECTOR]]
        if bad:
            sys.exit(f"ABORT: image differs from live flash outside sdram.apu window at {[hex(s) for s in bad[:8]]}")

        vm = [s for s in range(FW_END, FLASH_SIZE, SECTOR) if live[s:s + SECTOR] != img[s:s + SECTOR]]
        print(f"firmware area outside sdram.apu (uboot/dir/cmd_zone/res/audlogo): IDENTICAL; VM sectors ignored: {len(vm)}")

        todo = [s for s in range(WIN_START, WIN_END, SECTOR) if live[s:s + SECTOR] != img[s:s + SECTOR]]
        print(f"sdram.apu sectors to program: {len(todo)}/{(WIN_END - WIN_START) // SECTOR}"
              + (f" ({todo[0]:#x}..{todo[-1] + SECTOR:#x})" if todo else ""))
        if not todo:
            print("flash already matches target image!")
            return
        if not a.write:
            print("DRY RUN OK — pass --write to erase & program sdram.apu")
            return

        os.makedirs(a.backup_dir, exist_ok=True)
        bk = os.path.join(a.backup_dir, f"live_{time.strftime('%Y%m%d-%H%M%S')}_{WIN_START:06x}-{WIN_END:06x}.bin")
        open(bk, "wb").write(live[WIN_START:WIN_END])
        print(f"backed up live sdram.apu window -> {bk}")

        t1 = time.time()
        for i, s in enumerate(todo):
            want = img[s:s + SECTOR]
            for attempt in range(3):
                dev.erase_sector(s)
                if want != b"\xff" * SECTOR:
                    dev.write(s, want)
                if dev.read(s, SECTOR) == want:
                    break
                print(f"  sector {s:#x}: verify mismatch, retry {attempt + 1}", flush=True)
            else:
                sys.exit(f"FAILED to program sector {s:#x}; backup in {bk}")
            if (i + 1) % 10 == 0 or (i + 1) == len(todo):
                print(f"  [{i + 1:3d}/{len(todo)}] {s:#x} ok ({time.time() - t1:.1f}s)", flush=True)

        print("performing full end-to-end read-back verification of 0x015000..0x08f000 ...")
        final = dev.read(WIN_START, WIN_END - WIN_START)
        assert final == img[WIN_START:WIN_END], "FINAL VERIFY MISMATCH!"
        # Also re-verify Sector 0 & uboot are untouched
        assert dev.read(0, 0x2000) == img[0:0x2000], "Sector 0 / uboot check failed!"
        sha = hashlib.sha256(final).hexdigest()
        print(f"DONE: sdram.apu verified 100% (SHA-256={sha}). Power-cycle the camera to boot the new firmware!")
    finally:
        dev.close()


if __name__ == "__main__":
    main()
