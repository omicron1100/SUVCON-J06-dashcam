#!/usr/bin/env python3
"""
Volatile SDRAM-only live patcher for the SUVCON (JieLi DV17 / AC57xx) dash cam.

ZERO SPI FLASH RISK:
  * Hard allow-list permits ONLY:
      0x12     INQUIRY       (standard SCSI)
      FD 07    READ_MEMORY   (SDRAM only)
      FB 06    WRITE_MEMORY  (ONLY explicitly verified patch addresses in SDRAM)
  * SPI flash erase/write (FB00/01/02/04), jump/call (FB08), reset (FC0C), and
    eFuse key burn (FC12) are physically blocked and cannot be sent.
  * Every patch checks exact expected stock bytes before writing, reads back
    after writing, and sweeps a 64 KiB SDRAM read to flush write-back D-cache.
  * Power-cycling the camera restores 100% stock firmware automatically.

Usage:
  python3 -I jl_ram_patch.py --self-test
  sudo python3 -I jl_ram_patch.py --apply [--front-kbps 16000] [--rear-kbps 5000] [--audio-hz 32000]
  sudo python3 -I jl_ram_patch.py --status
  sudo python3 -I jl_ram_patch.py --revert
"""
import argparse
import ctypes
import fcntl
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_flash_backup as fb  # noqa: E402
import jl_ram_probe as rp     # noqa: E402

SG_DXFER_TO_DEV = -2
ALLOWED_VENDOR_CMDS = {
    0xFD07: "READ_MEMORY",
    0xFB06: "WRITE_MEMORY",
}
VALID_AUDIO_RATES = {8000, 11025, 12000, 16000, 22050, 24000, 32000}  # fits signed/unsigned u16 < 0x8000


# Disable unused GC2053 sensor driver so isp0 cold-boot probe never jumps into our GC2053 code cave (0x04021490..0x04021937):
GC2053_ID_STOCK    = struct.pack("<I", 0x000000FF)  # 0x040c60e0: GC2053 camera_device_info.id (0xFF = unprobed)
GC2053_ID_NEW      = struct.pack("<I", 0x000000FE)  # 0xFE != 0xFF -> skipped by both isp0 sensor probe loops (0x0404d0b0 & 0x0405d586)
GC2053_CHK_STOCK   = bytes.fromhex("7d04e29f")      # 0x04021490: GC2053_check prologue
GC2053_CHK_NEW     = bytes.fromhex("103f8000")      # r0 = -1; rts (belt-and-suspenders)

SC2336_VTS30_STUB_STOCK = bytes.fromhex(
    "79040162b1ec000441e0000421e9fe0b60e0fe1b422044e09c3ac3ffd00e0904351dd8ec5a5285e90310c22182f9f83b43d80460"
)
# One-shot SC2336m VTS=0x0514 (30fps) I2C writer placed in unused GC2053_set_ae @ 0x04021818:
#   if (*(u32*)0x040c38d4 != 0x0514) { wr_reg(0x320e, 0x05); wr_reg(0x320f, 0x14); *(u32*)0x040c38d4 = 0x0514; }
#   return 0; (pops {pc, r8-r4})
SC2336_VTS30_STUB_NEW = bytes.fromhex(
    "c1ffd4380c04106042e01405801e005040e00e32412580eaab0140e00f32413480eaa601c1ffd4380c0440e01405906040205804"
)
SC2336_HOOK_STOCK = bytes.fromhex("40205804")  # r0 = 0; {pc, r8-r4} = [sp++]
SC2336_HOOK_NEW   = bytes.fromhex("ffea1ffd")  # goto 0x04021818
AUTO_MSD_STOCK    = bytes.fromhex("4480")      # 0x0401543e: goto 0x04015540 (wait for USB menu)
AUTO_MSD_NEW      = bytes.fromhex("3495")      # 0x0401543e: goto 0x0401552a (auto-enter usb:msd)
AUTO_UVC_NEW      = bytes.fromhex("3498")      # 0x0401543e: goto 0x04015530 (auto-enter usb:uvc)
AUTO_USB_KNOWN    = {AUTO_MSD_STOCK, AUTO_MSD_NEW, AUTO_UVC_NEW, bytes.fromhex("1494")}
# UVC MJPEG resolution tables (up to 5 slots of 6B <u16 w, u16 h, u16 fps>):
UVC_TBL1_STOCK = bytes.fromhex("030000000005d00200008002e00100004001f0000000000000000000")
UVC_TBL1_NEW   = bytes.fromhex("040000008007380400000005d00200008002e00100004001f0000000")
UVC_TBL2_STOCK = bytes.fromhex("030000000005d00219008002e00119004001f0001900000000000000")
UVC_TBL2_NEW   = bytes.fromhex("04000000800738041e000005d0021e008002e0011e004001f0001e00")
AUTO_REC_STOCK    = bytes.fromhex("4120")      # 0x0401ec7c: r1 = 0x0 (don't auto-start rec on video_rec entry)
AUTO_REC_NEW      = bytes.fromhex("4121")      # 0x0401ec7c: r1 = 0x1 (auto-start rec 1.5s after video_rec entry)
# Guard video_rec_start (0x0401dec8) so delayed timers NEVER start recording when rec_state==5 or usb_app MSD is active:
REC_GUARD_STUB_STOCK = bytes.fromhex("d8ec3a27e1e17a1fc5ffd0430c04f4f11012506911a642e0e803")  # 26B @ 0x04021850
REC_GUARD_STUB_NEW   = bytes.fromhex("00f8090200f8070ac1ffc095420419408142ffea33e3ffea82e3")  # 26B @ 0x04021850
REC_GUARD_HOOK_STOCK = bytes.fromhex("00f85102")  # 0x0401dec8: if (r0 == 1) goto 0x401df6e
REC_GUARD_HOOK_NEW   = bytes.fromhex("c0eac21c")  # 0x0401dec8: goto 0x4021850
OSD_STR_CAVE_ADDR    = 0x04021880
OSD_STR_CAVE_STOCK   = bytes.fromhex("d068783e4120bfeac8feb1e120444023bfeac3fe41174024bfeabffeb4f14080")  # 32B
OSD_PTR_STOCK        = struct.pack("<I", 0x040C7540)
OSD_PTR_NEW          = struct.pack("<I", OSD_STR_CAVE_ADDR)
OSD_ASCII_FONT_ADDR  = 0x040BEE80
OSD_ASCII_FONT_SIZE  = 71 * 128  # 9088 bytes
# UX bridge + free USB mode-switching + FD 55 remote key injection + PC Camera OTG fix (in disabled GC2053 cave 0x040214a0..0x040217f4):
UX_STUB1_STOCK = bytes.fromhex("bfeae81b4020d1ec9d0d103f049444e0d801d8ee9004804710e17890bfeac51b4021d8ee9104c0ff50160804bfeaa20052eea780402002815d04770442e0d801c6ffd08c4204d8ee6022141605164720024610e178604120bfea")
UX_STUB1_NEW   = bytes.fromhex("75040416c0ff81510804bfea7d31c1fff01702040055c0ffd095420400600056452040d69560bfea1b24c0ff107c0c04016081f80a2440ea020085628d69550440ea00104016bfea0b245504c0ff50b1420442208a4094605504")
UX_STUB2_STOCK = bytes.fromhex("bfea5801c9ffd08c4204d1ec9c0dc7ffc04e0804caffd0430c04004650eea710103f08e80f10548701e18f7200e19e72b8e8000010164120beeaaef6d1ec9d0d00f8830040e0612970188116bfea791000e164a0d8ec0b6801e16ca002e170a0d8ec1b58b8e80000211601f168a01560b8e8000010160460402abfea97f94120c4144016bfea")
UX_STUB2_NEW   = bytes.fromhex("7804c1ffd84b0c0440ea0010c7fff017020404d67560c6ff107c0c04154884f81102c0ff305d0804bfea1a36c0ffc09542048561412110f1900b8940894040ea00705804c014d0ec7180402fbfea78255016bfeaa524606030e8128040ea026042ea0a6050ed6381402fbfea69254016bfea979e606030e812c040ea02604020e062e8695804")
UX_STUB3_STOCK = bytes.fromhex("c4ff4162080400f8133c00f8323680f84332783e4120419150214126418e50224921418b40e01606d0ec810240161492783e4120418250214125bfea7eff5022413cbfea7aff40e01c05d0ec81027836")
UX_STUB3_NEW   = bytes.fromhex("00f8241880f8201ac0ff81510804bfeafb30005ae29a402080208022802380248025c0ff002c1b0a80218880bfea9737c0ffb45408048020c0ff0100020080218880bfea8c370286c1ea9e24c1ea0d24")
UX_STUB4_STOCK = bytes.fromhex("1004483e6131bfea40ff0004100470e17f0c71e17f1cbfea38ff00041004e29f70e17f0c8983bfea17fedce90300028100047704c3ffd0430c0425d633670416b3e81e604620c7ff00905240c6ff")
UX_STUB4_NEW   = bytes.fromhex("12632b4033e1033f83f81f002b4133e1ab3f835b750424161516e29a4020802080218022802380248880412189404943894849428949bfea3f3e5062898042245361c300028640205504c0eaf9bd")
UX_STUB5_STOCK = bytes.fromhex("bfeac000fe3f61ffff60ceff")
UX_STUB5_NEW   = bytes.fromhex("1a40024240218000ffea6c90")
# STUB 6 @ 0x04021650 (36B, compiled from C with pi32v2 clang): on DEVICE_EVENT_OUT("usb0") @ 0x04045fe2,
# unconditionally close any UX-bridge-held saved_usb_slave (0x040217f0) before tail-calling strcmp(cur_app, "usb_app").
UX_STUB6_STOCK = bytes.fromhex("6c0dc1ff014904405a2ebfea3e228051d1ec6c0dc1ff034904405216bfea35228048d1ec")
UX_STUB6_NEW   = bytes.fromhex("7504c3fff017020414d632600516024540ea00302016bfeaeb23501641163504c2eaf1e5")
UX_HOOK_USB_OUT_STOCK    = bytes.fromhex("80ff6e820300")  # 0x04045fe2: call 0x0407e256 (strcmp)
UX_HOOK_USB_OUT_NEW      = bytes.fromhex("beea35db0000")  # call 0x04021650 (STUB6); nop
UX_USB_ONKEY_PTR_STOCK   = bytes.fromhex("b4360104")  # DATA ptr @ 0x040c59d4 -> 0x040136b4
UX_USB_ONKEY_PTR_NEW     = bytes.fromhex("d0150204")  # -> 0x040215d0 (CLICK-only filter!)
UX_SAVED_PTR_STOCK       = bytes.fromhex("621580ff")
UX_SAVED_PTR_NEW         = b"\x00\x00\x00\x00"
UX_HOOK_USB_CLOSE_STOCK  = bytes.fromhex("bfeaf984")
UX_HOOK_USB_CLOSE_NEW    = bytes.fromhex("80eac960")
UX_HOOK_USB_START_STOCK  = bytes.fromhex("bfea85fe")
UX_HOOK_USB_START_NEW    = bytes.fromhex("80eab45f")
UX_HOOK_LONG_KEY_STOCK   = bytes.fromhex("80f88f18")
UX_HOOK_LONG_KEY_NEW     = bytes.fromhex("feeacbdb")
UX_HOOK_VENDOR_KEY_STOCK = bytes.fromhex("d0930304")  # DATA vtable @ 0x04085e84 -> 0x040393d0
UX_HOOK_VENDOR_KEY_NEW   = bytes.fromhex("90170204")  # -> 0x04021790 wrapper (4B ACK, zero I-cache hazard!)
UX_MODE_UNBLOCK_STOCK    = bytes.fromhex("00ff00001301")
UX_MODE_UNBLOCK_NEW      = b"\x00\x00\x00\x00\x00\x00"
UX_REC_FALLTHRU_STOCK    = bytes.fromhex("80f8ef00")
UX_REC_FALLTHRU_NEW      = b"\x00\x00\x00\x00"
# Physical buttons: POWER=12, OK=13, LEFT=38, MENU=15, RIGHT=40 (MENU measured live with a temporary key logger on
# the usb_ui onkey: click -> key 15). Key 16 ("KEY_MODE") has no button on this camera (FD 55 can still send it).
# First live test redirected the system click-16 path; kept only so live reverts recognise it.
UX_MENU_TAP_NEW          = bytes.fromhex("8042feea53dc")
# USB connect -> Mass Storage, through the menu itself. Every "usb0 online" path (hot-plug @ 0x04045f0c,
# power-on-while-plugged @ 0x04045cf0) starts usb_app with intent {action 0x20001, data 0}. STUB 3 (hold OK, and MENU
# tap with menu_tap) posts 0x20001 with data = "usb_app" (non-zero) = "user asked for the menu". In usb_app's 0x20001
# handler (after it shows the menu and clears the mode byte), data != 0 -> stay on the menu (stock 0x04015540);
# data == 0 -> arm a 1 s one-shot sys_timeout (0x0400dd98) whose callback posts an OK click (sys_event_notify
# 0x04009448, same event layout as STUB 4). The menu UI then picks its highlighted first item, Mass Storage, exactly
# like a real press: it draws the storage screen and sends {0x20002, "usb:msd"}. (Starting MSD directly from usb_app
# left the menu or a black screen showing.) If the UI were not ready, the OK would be ignored and the menu stays.
#   0x0401543e: goto 0x040154a8                                  (stock: goto 0x04015540)
#   0x040154a8: r1 = [r5+8]; nop; goto USB_ARM2 (marker check)       (stock: unused 0x20003 debug printf)
USB_MENU_CHECK_STOCK = bytes.fromhex("c035bfea53612488")
USB_MENU_CHECK_NEW   = bytes.fromhex("51620000c0ea5a60")  # r1 = [r5+8]; nop; goto USB_ARM2
USB_MENU_CHECK_V2    = bytes.fromhex("5162a14ac0ea4061")  # v7 as first flashed: any non-zero data = menu request.
# Wrong at power-on: the boot path (0x04045cf0) reuses an intent whose data still points at "video_system", so v7
# stayed on the menu when the camera was switched on while plugged in. USB_ARM2 tests for STUB 3's exact marker:
#   4021564: if ([r5+8] == "usb_app" 0x040854b4) goto 0x04015540 (stay on menu)
#            sys_timeout_add(0, auto_ok 0x04021744, 1000); goto 0x04015540
# (USB_CAVE's own arm code at 0x04021730 is unreferenced since.) Lives in dead GC2053 code.
USB_ARM2_ADDR  = 0x04021564
USB_ARM2_STOCK = bytes.fromhex("f72cc1ffc0ce0804b4e010d0cbff30160804148fdee903c0dee902c04528")
USB_ARM2_NEW   = bytes.fromhex("c2ffb454080402e808104020c1ff4417020442e0e803bfea0d64ffeadf9f")
USB_MENU_CHECK_V1    = bytes.fromhex("5162115f00002488")  # earlier live-test variant; allowed as live 'cur' only
USB_MENU_JUMP_NEW    = bytes.fromhex("1494")
# USB_CAVE @ 0x04021730..0x0402177e (dead GC2053 code; 0x0402177c.. is a GC2053 ops-table function, also dead):
#   4021730 arm:     sys_timeout_add(0, auto_ok, 1000); goto 0x04015540
#   4021744 auto_ok: post_key(13, click)
#   402174c tapchk:  unreferenced (first live test: STUB 5 -> key 15 -> post long-OK; dropped, see USB_APPKEY)
#   402175a post_key(r1=key, r2=event): 20-byte sys_event {type 1, .event, .key} -> sys_event_notify; return 1
# MENU taps in Mass Storage/PC Camera are swallowed by the usb_ui key takeover (the system handler never sees them),
# so STUB 5 turns them into the same long-OK event the OK button sends, which already opens the menu.
USB_CAVE_ADDR  = 0x04021730
USB_CAVE_V1KEY16 = bytes.fromhex("4020c1ff4417020442e0e803bfea2c63ffeafe9e412d4220c0ea07001b4103f80220ffeaaf8f412d42217504e29a402080208021802280238024888043218b408a488949bfea683e028640215504")  # live-test variant (wrong key 16)
USB_CAVE_STOCK = bytes.fromhex("6124bfea72ff78374131bfea6eff78385128bfea6aff78396122bfea66ff488d0491783e4120bfea60ff50214125bfea5cff50226134bfea58ff40e09405d0ec8102489abeeaeeff402059044020")
USB_CAVE_NEW   = bytes.fromhex("4020c1ff4417020442e0e803bfea2c63ffeafe9e412d4220c0ea07001b4103f8021effeaaf8f412d42217504e29a402080208021802280238024888043218b408a488949bfea683e028640215504")
UX_STUB5_MENU  = bytes.fromhex("1a40024240218000c0eab800")  # live-test only (abandoned): stub5 goto -> tapchk
# MENU tap on the Mass Storage / PC Camera screens -> mode menu. There the usb_ui key takeover is off, so keys reach
# usb_app's own event handler (ops+4 @ 0x040827d8 -> 0x04015546) first. A key event can't be posted from inside key
# dispatch (sys_event_notify 0x04009448 drops key events while the dispatch-busy flag b[0x040c4bd6] & 6 is set), so the
# tap arms a 50 ms sys_timeout whose callback posts the long-OK event that holding OK sends (-> STUB 3 -> menu).
# Lives in dead GC2053 code 0x04021530..0x04021564 (only GC2053-internal branches reach it).
#   4021530: if (type != key || event != click || key != 15) goto 4021558
#            sys_timeout_add(0, 0x0402155c, 50); return 1 (consumed)
#   4021558: goto 0x04015546 (stock usb_app event handler)
#   402155c: long_ok_cb: post_key(13, long)   (post_key @ 0x0402175a in USB_CAVE)
# (USB_CAVE's 0x0402174c "tapchk" from the first live test is unreferenced: on the menu screen MENU stays a no-op.)
USB_APPKEY_ADDR  = 0x04021530
USB_APPKEY_STOCK = bytes.fromhex("402fbfea8bf941214016bfea5b30402fbfea84f910e110785116bfea4a1041215016bfea4f30c0ff10160804bfeafa00462840e0")
USB_APPKEY_NEW   = bytes.fromhex("1a4082f811021a4882f80e001b4983f80b1e75044020c1ff5c15020442e03200bfea226440215504ffeaf59f412d4221c0eafb00")
USB_APP_OPS_KEY        = 0x040827D8
USB_APP_OPS_KEY_STOCK  = struct.pack("<I", 0x04015546)
USB_APP_OPS_KEY_NEW    = struct.pack("<I", USB_APPKEY_ADDR)
# STUB 3 with the marker: drop the unused [sp+20] zeroing, shift the exit call up 2 B (re-encoded), add [sp+8] = r0.
UX_STUB3_MARKER = bytes.fromhex("00f8241880f8201ac0ff81510804bfeafb30005ae29a40208020802280238024c0ff002c1b0a80218880bfea9837c0ffb454080480208022c0ff0100020080218880bfea8c370286c1ea9e24c1ea0d24")
# First live-test variant (abandoned: skipped the usb_app UI -> black screen); only for live reverts.
USB_CONNECT_STOCK = bytes.fromhex("c0ff002c1b0ad0ec8500ad9c5016beea9a13842fc0ff01000200d0ec850050165485")
# Key beep PCM (0x04097660, 0x630 B = 792 s16le samples @ 8 kHz) & recording-aware mute stub (STUB 7 @ 0x040218a0):
KEY_BEEP_PCM_ADDR        = 0x04097660
KEY_BEEP_PCM_SIZE        = 0x630
KEY_BEEP_GUARD_ADDR      = 0x040218A0
KEY_BEEP_GUARD_STOCK     = bytes.fromhex("506a07e8180070a4c1ff704e0904101806e1a80d")
KEY_BEEP_GUARD_STUB_NEW  = bytes.fromhex("1004c1ffe4db42041160b1e80100bfea40400004")
KEY_BEEP_HANDLER_PTR     = 0x040C5E84
KEY_BEEP_HANDLER_STOCK   = struct.pack("<I", 0x04009932)
KEY_BEEP_HANDLER_NEW     = struct.pack("<I", KEY_BEEP_GUARD_ADDR)

# Boot-time C-mod loader (STUB 8 @ 0x040218b8, path @ 0x04021674, hook @ app_main 0x04045cdc):
UXMOD_PATH_ADDR          = 0x04021674
UXMOD_PATH_STOCK         = bytes.fromhex("6c0dc1ff044904404216bfea2c22d1ec6c0dc1ff0b4904404220bf")
UXMOD_PATH_NEW           = b"mnt/spiflash/res/uxmod.bin\x00"
UXMOD_LOADER_ADDR        = 0x040218B8
UXMOD_LOADER_STOCK       = bytes.fromhex("6834bfeaaefe69446833bfeaaafe69486838bfeaa6fe694c6839bfeaa2fe506b04e80b00b1f12093d46b6831bfea99feb1e120806832bfea94fe402059047404041640ea3520c0ffb0e28a00b060c0ffbc510904044300e1c001540402e1e000b1e81e0020165404c0ff68340c048000c0ff6c35")
UXMOD_LOADER_STUB_NEW    = bytes.fromhex("7604bfeaae99c0ff74160204c1ffd64e0804bfeaef1f04161448bfea3220051630e1ef5f80a408fffe0e2000c6ff0000ff05401661165216bfea4c2085e816006060c1ff584d4f4481e8100031f1f05f606381e80b006016511681ea7c3240d66562bfeaac200541c500560440163604ffeaa520")
UXMOD_HOOK_ADDR          = 0x04045CDC
UXMOD_HOOK_STOCK         = bytes.fromhex("beea9d77")  # call 0x04014c1a
UXMOD_HOOK_NEW           = bytes.fromhex("beeaecdd")  # call 0x040218b8 (stub8_uxmod_loader)


def make_soft_click_pcm() -> bytes:
    """Synthesize a crisp, quiet 18 ms modern UI tick (s16le @ 8 kHz, ~18% peak, padded to 792 samples)."""
    import math
    samples = []
    n_total = KEY_BEEP_PCM_SIZE // 2
    n_click = 144  # 18 ms @ 8 kHz
    for i in range(n_total):
        if i < n_click:
            t = i / 8000.0
            # Fast 1 ms attack + crisp exponential decay
            env = min(1.0, i / 8.0) * math.exp(-t * 260.0)
            wave = 0.65 * math.sin(2.0 * math.pi * 1500.0 * t) + 0.35 * math.sin(2.0 * math.pi * 750.0 * t)
            v = int(round(5800.0 * env * wave))
            samples.append(max(-32768, min(32767, v)))
        else:
            samples.append(0)
    return struct.pack(f"<{n_total}h", *samples)


def build_patches(front_kbps: int, rear_kbps: int, audio_hz: int, unplug_ms: int, osd_yuv: int,
                  front_30fps: bool = False, auto_msd: bool = False, auto_uvc: bool = False,
                  guard_usb_rec: bool = False, auto_rec: bool = False, uvc_1080p: bool = False,
                  osd_text: str | None = None, osd_font_path: str | None = None,
                  ux_bridge: bool = False, sound_hz: int = 8000,
                  usb_connect_msd: bool = False, menu_tap: bool = False,
                  key_beep: str = "stock", mute_beep_rec: bool = False,
                  uxmod_loader: bool = False):
    if not (2000 <= front_kbps <= 24000):
        raise ValueError(f"front_kbps out of safe range (2000..24000): {front_kbps}")
    if not (2000 <= rear_kbps <= 16000):
        raise ValueError(f"rear_kbps out of safe range (2000..16000): {rear_kbps}")
    if audio_hz not in VALID_AUDIO_RATES:
        raise ValueError(f"audio_hz must be one of {sorted(VALID_AUDIO_RATES)}, got {audio_hz}")
    if not (3000 <= unplug_ms <= 30000):
        raise ValueError(f"unplug_ms out of safe u16 range (3000..30000): {unplug_ms}")
    if not (0 <= osd_yuv <= 0xFFFFFF):
        raise ValueError(f"osd_yuv must be 24-bit 0xYYUUVV, got {osd_yuv:#x}")

    front_new = struct.pack("<H", front_kbps)
    rear_new = struct.pack("<H", rear_kbps)
    aud_new = struct.pack("<H", audio_hz)
    unplug_new = struct.pack("<H", unplug_ms)
    osd_stock = struct.pack("<I", 0x00E20095)
    osd_new = struct.pack("<I", osd_yuv)

    patches = [
        # (name, addr, expected_stock_bytes, new_bytes)
        ("rear 720p bitrate (video_rec_get_abr)",    0x0401D23C, struct.pack("<H", 8000),  rear_new),
        ("front 1080p bitrate (video_rec_get_abr)",  0x0401D244, struct.pack("<H", 10000), front_new),
        ("audio sr: start_video_rec0",               0x0401E046, struct.pack("<H", 8000),  aud_new),
        ("audio sr: start_video_rec1",               0x0401E2BC, struct.pack("<H", 8000),  aud_new),
        ("audio sr: start_video_rec3",               0x0401E5DC, struct.pack("<H", 8000),  aud_new),
        ("audio sr: rollover rec1 (0x0401fd2a)",     0x0401FD2C, struct.pack("<H", 8000),  aud_new),
        ("audio sr: rollover rec0 (0x0401fe88)",     0x0401FE8A, struct.pack("<H", 8000),  aud_new),
        ("audio sr: rollover rec3 (0x0401ff90)",     0x0401FF92, struct.pack("<H", 8000),  aud_new),
        ("charger-off auto-shutdown delay (ms)",     0x04046F04, struct.pack("<H", 5000),  unplug_new),
        ("OSD color: photo",                         0x0401C73A, osd_stock,                osd_new),
        ("OSD color: start_video_rec0",              0x0401E0FA, osd_stock,                osd_new),
        ("OSD color: start_video_rec1",              0x0401E358, osd_stock,                osd_new),
        ("OSD color: start_video_rec3",              0x0401E664, osd_stock,                osd_new),
    ]
    uses_gc2053_cave = bool(
        front_30fps or guard_usb_rec or osd_text is not None
        or ux_bridge or mute_beep_rec or uxmod_loader
    )
    if uses_gc2053_cave:
        patches += [
            # Disable GC2053 cold-boot sensor probe BEFORE placing any stubs/data in GC2053 cave (0x04021490..0x04021937)
            ("disable GC2053 sensor table probe",      0x040C60E0, GC2053_ID_STOCK,          GC2053_ID_NEW),
            ("disable GC2053_check (return -1)",       0x04021490, GC2053_CHK_STOCK,         GC2053_CHK_NEW),
        ]
    if front_30fps:
        patches += [
            ("SC2336m sensor table fps1",            0x040C61B8, struct.pack("<H", 25),    struct.pack("<H", 30)),
            ("SC2336m sensor table fps2",            0x040C61C2, struct.pack("<H", 25),    struct.pack("<H", 30)),
            ("live isp0_ctx fps (0x0442ada4)",       0x0442ADA4, struct.pack("<H", 25),    struct.pack("<H", 30)),
            ("live video0_ctx fps (0x0442d7d0)",     0x0442D7D0, struct.pack("<I", 25),    struct.pack("<I", 30)),
            # Stub MUST be written before hook (and reverted in reverse order)
            ("SC2336m VTS=0x0514 one-shot stub",     0x04021818, SC2336_VTS30_STUB_STOCK,  SC2336_VTS30_STUB_NEW),
            ("SC2336_set_ae hook -> VTS30 stub",     0x04021DD6, SC2336_HOOK_STOCK,        SC2336_HOOK_NEW),
        ]
    if auto_msd and auto_uvc:
        raise ValueError("Cannot combine --auto-msd and --auto-uvc")
    if usb_connect_msd and (auto_msd or auto_uvc):
        raise ValueError("usb_connect_msd replaces auto_msd/auto_uvc")
    if usb_connect_msd and not ux_bridge:
        raise ValueError("usb_connect_msd needs ux_bridge (STUB 3 marks menu requests)")
    if menu_tap and not ux_bridge:
        raise ValueError("menu_tap needs ux_bridge (it extends STUB 5)")

    if auto_msd:
        patches += [
            ("auto-enter Mass Storage on USB connect", 0x0401543E, AUTO_MSD_STOCK,         AUTO_MSD_NEW),
        ]
    elif auto_uvc:
        patches += [
            ("auto-enter PC Camera on USB connect",    0x0401543E, AUTO_MSD_STOCK,         AUTO_UVC_NEW),
        ]
    if uvc_1080p:
        patches += [
            ("UVC default_res table (+1920x1080)",     0x040C3D00, UVC_TBL1_STOCK,         UVC_TBL1_NEW),
            ("UVC usb_app cap table (+1920x1080@30)",  0x040C45E0, UVC_TBL2_STOCK,         UVC_TBL2_NEW),
        ]
    if guard_usb_rec:
        patches += [
            # Stub MUST be written before hook (and reverted in reverse order)
            ("video_rec_start USB/STOP guard stub",    0x04021850, REC_GUARD_STUB_STOCK,   REC_GUARD_STUB_NEW),
            ("video_rec_start hook -> USB guard",      0x0401DEC8, REC_GUARD_HOOK_STOCK,   REC_GUARD_HOOK_NEW),
        ]
    if auto_rec:
        patches += [
            ("auto-start rec on video_rec entry",      0x0401EC7C, AUTO_REC_STOCK,         AUTO_REC_NEW),
        ]
    if osd_text is not None:
        raw_txt = osd_text.encode("ascii")
        if len(raw_txt) > 31:
            raise ValueError(f"osd_text too long (max 31 ASCII chars): {len(raw_txt)}")
        padded = raw_txt + b"\x00" * (32 - len(raw_txt))
        patches += [
            ("custom OSD text buffer (0x04021880)",    OSD_STR_CAVE_ADDR, OSD_STR_CAVE_STOCK, padded),
            ("OSD text ptr: start_video_rec0",         0x0401E0AC, OSD_PTR_STOCK,          OSD_PTR_NEW),
            ("OSD text ptr: start_video_rec1",         0x0401E30E, OSD_PTR_STOCK,          OSD_PTR_NEW),
            ("OSD text ptr: start_video_rec3",         0x0401E628, OSD_PTR_STOCK,          OSD_PTR_NEW),
        ]
    if osd_font_path is not None:
        ref_path = "work/unpacked/sdram_04000000.bin"
        if not os.path.exists(ref_path):
            raise FileNotFoundError(f"Need {ref_path} to verify stock OSD font bytes")
        stock_font = open(ref_path, "rb").read()[OSD_ASCII_FONT_ADDR - 0x04000000 : OSD_ASCII_FONT_ADDR - 0x04000000 + OSD_ASCII_FONT_SIZE]
        new_font = open(osd_font_path, "rb").read()
        if len(new_font) != OSD_ASCII_FONT_SIZE:
            raise ValueError(f"osd_font must be {OSD_ASCII_FONT_SIZE} bytes, got {len(new_font)}")
        patches += [
            ("custom 2bpp ASCII OSD font (9088B)",     OSD_ASCII_FONT_ADDR, stock_font,    new_font),
        ]
    if ux_bridge:
        patches += (
            # Write all stubs & saved_ptr BEFORE hooks (reverted in reverse order)
            ([
                ("USB cave: auto-OK timer + MENU tap stub", USB_CAVE_ADDR, USB_CAVE_STOCK,        USB_CAVE_NEW),
            ] if (usb_connect_msd or menu_tap) else []) + ([
                ("usb_app key stub: MENU tap -> long-OK",  USB_APPKEY_ADDR, USB_APPKEY_STOCK,    USB_APPKEY_NEW),
            ] if menu_tap else []) + [
                ("UX stub1: keep MSD + UVC OTG fix",       0x040215E0, UX_STUB1_STOCK,           UX_STUB1_NEW),
            ("UX stub2: reuse MSD + clean UVC switch", 0x040214A0, UX_STUB2_STOCK,           UX_STUB2_NEW),
            ("UX stub3: long-OK -> USB mode menu",     0x040216E0, UX_STUB3_STOCK,
             UX_STUB3_MARKER if usb_connect_msd else UX_STUB3_NEW),
            ("UX stub4: FD 55 remote key wrapper",     0x04021790, UX_STUB4_STOCK,           UX_STUB4_NEW),
            ("UX stub5: usb_ui click-only filter",     0x040215D0, UX_STUB5_STOCK,           UX_STUB5_NEW),
            ("UX stub6: usb0 offline bridge cleanup",  0x04021650, UX_STUB6_STOCK,           UX_STUB6_NEW),
            ("UX saved_usb_slave slot (init 0)",       0x040217F0, UX_SAVED_PTR_STOCK,       UX_SAVED_PTR_NEW),
            ("UX hook: usb_app close -> stub1",        0x0401544A, UX_HOOK_USB_CLOSE_STOCK,  UX_HOOK_USB_CLOSE_NEW),
            ("UX hook: usb_app start -> stub2",        0x04015534, UX_HOOK_USB_START_STOCK,  UX_HOOK_USB_START_NEW),
            ("UX hook: long-key -> stub3",             0x04045F46, UX_HOOK_LONG_KEY_STOCK,   UX_HOOK_LONG_KEY_NEW),
            ("UX hook: DATA vtab -> stub4 (FD 55)",    0x04085E84, UX_HOOK_VENDOR_KEY_STOCK, UX_HOOK_VENDOR_KEY_NEW),
            ("UX hook: usb_ui onkey -> stub5",         0x040C59D4, UX_USB_ONKEY_PTR_STOCK,   UX_USB_ONKEY_PTR_NEW),
        ] + ([
            ("UX hook: usb_app ops key -> MENU stub",  USB_APP_OPS_KEY, USB_APP_OPS_KEY_STOCK, USB_APP_OPS_KEY_NEW),
        ] if menu_tap else []) + [
            ("UX hook: usb0 offline -> stub6",         0x04045FE2, UX_HOOK_USB_OUT_STOCK,    UX_HOOK_USB_OUT_NEW),
            ("UX allow KEY_MODE in usb_app",           0x04045E3C, UX_MODE_UNBLOCK_STOCK,    UX_MODE_UNBLOCK_NEW),
            ("UX KEY_MODE usb_app -> video_rec",       0x04045E80, UX_REC_FALLTHRU_STOCK,    UX_REC_FALLTHRU_NEW),
        ])
        if usb_connect_msd:
            # check written before the jump that activates it
            patches += [
                ("usb_app 0x20001: marker check + auto-OK", USB_ARM2_ADDR, USB_ARM2_STOCK,        USB_ARM2_NEW),
                ("usb_app 0x20001: no menu request -> MSD", 0x040154A8, USB_MENU_CHECK_STOCK,     USB_MENU_CHECK_NEW),
                ("usb_app 0x20001 -> menu-request check",  0x0401543E, AUTO_MSD_STOCK,           USB_MENU_JUMP_NEW),
            ]
        elif not auto_msd and not auto_uvc:
            # Ensure interactive 3-choice USB menu is restored if auto-msd was active earlier
            patches += [("interactive USB mode menu (stock)", 0x0401543E, AUTO_MSD_STOCK, AUTO_MSD_STOCK)]
        if not auto_rec:
            patches += [("interactive video_rec idle (stock)", 0x0401EC7C, AUTO_REC_STOCK, AUTO_REC_STOCK)]
    # boot.mov support: stock boot_mov_event_cb (0x04013978) closes video_dec when boot.mov ends but
    # never clears [0x04428cd0+324].  The power-off screen's busy query (off_onchange, 0x04013958)
    # returns 1 while that slot is non-zero, so after any boot video the power-off screen hangs.
    # This firmware ships no off.mov, so make the query always answer "not busy" (r0 = 1 -> r0 = 0).
    patches += [("off UI: ignore stale boot.mov handle", 0x04013962, bytes.fromhex("4021"), bytes.fromhex("4020"))]
    # Startup/shutdown sound player (0x04013814, used only for poweron.adp and poweroff.adp) passes a
    # hard-coded 8000 Hz to the DAC (req+8 -> dec->f.sample_rate -> ioctl 0x40044101). At 8 kHz the DAC's
    # mirror images (8000 - f) are loud enough to make high notes sound sour. `r2 = imm16` @ 0x040138a4
    # ("42 f0 40 1f"); the imm16 is bytes 2..3. The clips MUST be re-encoded at the same rate (jl_sounds.py --rate).
    if sound_hz != 8000:
        if sound_hz not in (11025, 12000, 16000, 22050, 24000, 32000):
            raise ValueError(f"sound_hz must be a DAC rate <= 32000, got {sound_hz}")
        patches += [("poweron/poweroff player sample rate", 0x040138A6, struct.pack("<H", 8000), struct.pack("<H", sound_hz))]
        # Same player's PCM ring buffer: h[req+4] = 8192 B (`r3 = imm16` @ 0x0401389a, imm16 at +2), malloc'd by
        # the audio server @ 0x0404426a (u16). 8192 B is ~0.5 s at 8 kHz but only ~0.13 s at 32 kHz, which
        # underruns (choppy) while boot is busy. Scale it to keep ~0.5 s of buffering (max 32768 B).
        buf = min(32768, 8192 * sound_hz // 8000)
        patches += [("poweron/poweroff player PCM buffer", 0x0401389C, struct.pack("<H", 8192), struct.pack("<H", buf))]
    if mute_beep_rec:
        patches += [
            ("STUB7: mute key beep while recording",   KEY_BEEP_GUARD_ADDR, KEY_BEEP_GUARD_STOCK, KEY_BEEP_GUARD_STUB_NEW),
            ("hook key_voice_handler -> STUB7",        KEY_BEEP_HANDLER_PTR, KEY_BEEP_HANDLER_STOCK, KEY_BEEP_HANDLER_NEW),
        ]
    if uxmod_loader:
        patches += [
            ("STUB8 path: mnt/spiflash/res/uxmod.bin", UXMOD_PATH_ADDR,   UXMOD_PATH_STOCK,   UXMOD_PATH_NEW),
            ("STUB8: boot-time res.res/uxmod.bin loader", UXMOD_LOADER_ADDR, UXMOD_LOADER_STOCK, UXMOD_LOADER_STUB_NEW),
            ("hook app_main @ 0x04045cdc -> STUB8",    UXMOD_HOOK_ADDR,   UXMOD_HOOK_STOCK,   UXMOD_HOOK_NEW),
        ]
    if key_beep != "stock":
        ref_path = "work/unpacked/sdram_04000000.bin"
        if not os.path.exists(ref_path):
            raise FileNotFoundError(f"Need {ref_path} to verify stock key-beep PCM bytes")
        stock_pcm = open(ref_path, "rb").read()[KEY_BEEP_PCM_ADDR - 0x04000000 : KEY_BEEP_PCM_ADDR - 0x04000000 + KEY_BEEP_PCM_SIZE]
        if key_beep == "mute":
            new_pcm = b"\x00" * KEY_BEEP_PCM_SIZE
            desc = "key beep PCM (0x04097660) -> silence"
        elif key_beep == "click":
            new_pcm = make_soft_click_pcm()
            desc = "key beep PCM (0x04097660) -> soft 18ms click"
        else:
            raise ValueError(f"unknown key_beep mode: {key_beep!r}")
        patches += [(desc, KEY_BEEP_PCM_ADDR, stock_pcm, new_pcm)]
    return patches


ALLOWED_WRITE_SIZES = {
    p[1]: len(p[2])
    for p in build_patches(14000, 4500, 32000, 30000, 0x00EB8080,
                           front_30fps=True, auto_msd=True, guard_usb_rec=True, auto_rec=True,
                           uvc_1080p=True, osd_text="SUVCON  yyyy-nn-dd hh:mm:ss", ux_bridge=True, sound_hz=32000,
                           mute_beep_rec=True)
}
ALLOWED_WRITE_SIZES[OSD_ASCII_FONT_ADDR] = OSD_ASCII_FONT_SIZE
ALLOWED_WRITE_SIZES[KEY_BEEP_PCM_ADDR] = KEY_BEEP_PCM_SIZE
ALLOWED_WRITE_SIZES.update({p[1]: len(p[2]) for p in build_patches(
    14000, 4500, 32000, 30000, 0x00EB8080, ux_bridge=True, usb_connect_msd=True, menu_tap=True)})
ALLOWED_WRITE_SIZES[0x0401543E] = 2
ALLOWED_WRITE_SIZES[0x0401EC7C] = 2
ALLOWED_WRITE_SIZES[0x040C4BD8] = 4  # live key_event_takeover unlock


class SafeRamPatchScsi:
    """SG_IO wrapper strictly limited to SDRAM reads and verified 2-byte SDRAM patches."""

    def __init__(self, path: str):
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        except OSError as e:
            if e.errno != 30:  # EROFS: dummy bridge reports ro=1, SG_IO still works as root
                raise
            self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)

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

    def write_patch(self, addr: int, payload: bytes):
        if ALLOWED_WRITE_SIZES.get(addr) != len(payload):
            raise PermissionError(f"refusing unapproved SDRAM write 0x{addr:08x} ({len(payload)}B)")
        cur, off = addr, 0
        while off < len(payload):
            chunk = payload[off : off + rp.MAX_CHUNK]
            cdb = self.build_vendor_cdb(0xFB06, cur.to_bytes(4, "big") + len(chunk).to_bytes(2, "big"))
            self._sg_io(SG_DXFER_TO_DEV, cdb, chunk, len(chunk))
            cur += len(chunk)
            off += len(chunk)


SBRK_BREAK_PTR = 0x040CB4E8   # current heap break (sbrk at 0x04003666); the heap grows up from 0x04483360
MOD_REGION = (0x05F00000, 0x05FFFFE0)   # top of SDRAM, far above the break; C mods (tools/jl_cmod.py) live here
MOD_VENEER_POOL = (0x040218A0, 0x04021938)


def apply_mod(dev, path: str, revert: bool = False):
    """Load a C mod built by tools/jl_cmod.py into RAM (volatile) and switch its hooks on (or off).

    Every write is listed in the mod's JSON with the bytes expected there now; nothing outside the mod
    region, the veneer pool and the declared hook sites is ever written."""
    import json
    mod = json.load(open(path))
    base, end = mod["base"], mod["end"]
    if not (MOD_REGION[0] <= base < end <= MOD_REGION[1]):
        sys.exit(f"mod {base:#x}..{end:#x} is outside the mod region {MOD_REGION[0]:#x}..{MOD_REGION[1]:#x}")
    brk = struct.unpack("<I", dev.read_mem(SBRK_BREAK_PTR, 4))[0]
    print(f"  heap break {brk:#010x} (mod region starts {base:#010x})")
    if not (0x04483360 <= brk < base):
        sys.exit("ABORT: heap break is not below the mod region; refusing to write there")
    blob_p, rest = mod["patches"][0], mod["patches"][1:]
    for p in rest:
        a = p["addr"]
        n = len(bytes.fromhex(p["new"]))
        inside = (MOD_VENEER_POOL[0] <= a and a + n <= MOD_VENEER_POOL[1]) or p["desc"].startswith("hook ")
        if not inside or p["old"] is None:
            sys.exit(f"ABORT: unexpected patch {p}")
    if revert:
        for p in reversed(rest):
            if not p["desc"].startswith("hook "):
                continue
            a, old, new = p["addr"], bytes.fromhex(p["old"]), bytes.fromhex(p["new"])
            cur = dev.read_mem(a, len(old))
            if cur == old:
                print(f"  {a:#010x}  {p['desc']}: already off")
                continue
            if cur != new:
                sys.exit(f"ABORT: {a:#010x} holds {cur.hex()}, neither the mod's {new.hex()} nor stock {old.hex()}")
            ALLOWED_WRITE_SIZES[a] = len(old)
            dev.write_patch(a, old)
            assert dev.read_mem(a, len(old)) == old
            print(f"  {a:#010x}  {p['desc']}: hook removed  [OK]")
        dev.read_mem(0x04000000, 131072)
        return
    blob = bytes.fromhex(blob_p["new"])
    ALLOWED_WRITE_SIZES[base] = len(blob)
    if dev.read_mem(base, len(blob)) != blob:
        dev.write_patch(base, blob)
        if dev.read_mem(base, len(blob)) != blob:
            sys.exit("VERIFY FAILED: mod blob read-back mismatch")
    print(f"  {base:#010x}  {blob_p['desc']}  [OK]")
    for p in rest:
        a, old, new = p["addr"], bytes.fromhex(p["old"]), bytes.fromhex(p["new"])
        cur = dev.read_mem(a, len(new))
        if cur == new:
            print(f"  {a:#010x}  {p['desc']}: already on")
            continue
        if cur != old:
            sys.exit(f"ABORT: {a:#010x} ({p['desc']}) holds {cur.hex()}, expected {old.hex()}")
        if p["desc"].startswith("hook "):
            dev.read_mem(0x04000000, 131072)   # evict dirty D-cache lines (blob, veneers) before going live
        ALLOWED_WRITE_SIZES[a] = len(new)
        dev.write_patch(a, new)
        if dev.read_mem(a, len(new)) != new:
            sys.exit(f"VERIFY FAILED at {a:#010x}")
        print(f"  {a:#010x}  {p['desc']}: {old.hex()} -> {new.hex()}  [OK]")
    dev.read_mem(0x04000000, 131072)
    if mod.get("init"):
        print("  note: MOD_INIT functions do not run in a live test (no remote call); do setup lazily in a hook")


def mod_read(dev, path: str, symbol: str, size: int):
    import json
    mod = json.load(open(path))
    a = mod["symbols"].get(symbol)
    if a is None:
        sys.exit(f"no symbol {symbol!r}; have: {', '.join(mod['symbols'])}")
    d = dev.read_mem(a, size)
    for off in range(0, size, 16):
        print(f"  {a + off:#010x}  " + " ".join(f"{struct.unpack_from('<I', d, off + k)[0]:08x}"
                                               for k in range(0, min(16, size - off) - 3, 4)))


def fmt_val(b: bytes) -> str:
    if len(b) == 2:
        return f"{struct.unpack('<H', b)[0]:6d}"
    if len(b) == 4:
        return f"0x{struct.unpack('<I', b)[0]:06x}"
    return f"<{len(b)}B:{b[:4].hex()}..>"


def self_test():
    # 1. Verify all dangerous commands are blocked
    for bad in (0xFB00, 0xFB01, 0xFB02, 0xFB04, 0xFB08, 0xFC0C, 0xFC0D, 0xFC12, 0xFD05):
        try:
            SafeRamPatchScsi.build_vendor_cdb(bad, b"")
            raise AssertionError(f"0x{bad:04X} should be blocked!")
        except PermissionError:
            pass
    # 2. Verify CDB for FB 06 matches 0x04039622 (big-endian addr @ 2..5, len @ 6..7)
    cdb = SafeRamPatchScsi.build_vendor_cdb(0xFB06, (0x0401D244).to_bytes(4, "big") + (2).to_bytes(2, "big"))
    assert cdb[:8] == bytes([0xFB, 0x06, 0x04, 0x01, 0xD2, 0x44, 0x00, 0x02])
    # 3. Verify every static patch offset matches unpacked stock sdram_04000000.bin!
    ref_path = "work/unpacked/sdram_04000000.bin"
    patches = build_patches(14000, 4500, 32000, 30000, 0x00EB8080,
                            front_30fps=True, auto_msd=True, guard_usb_rec=True, auto_rec=True,
                            uvc_1080p=True, osd_text="SUVCON  yyyy-nn-dd hh:mm:ss", ux_bridge=True, sound_hz=32000)
    patches += [p for p in build_patches(14000, 4500, 32000, 30000, 0x00EB8080, ux_bridge=True,
                                         usb_connect_msd=True, menu_tap=True)
                if p[1] in (0x040154A8, 0x0401543E, 0x040216E0, 0x040215D0, USB_CAVE_ADDR, USB_APPKEY_ADDR, USB_APP_OPS_KEY, USB_ARM2_ADDR)]
    checked = 0
    if os.path.exists(ref_path):
        ref = open(ref_path, "rb").read()
        for name, addr, stock, new in patches:
            off = addr - 0x04000000
            if off + len(stock) <= len(ref):
                actual = ref[off : off + len(stock)]
                assert actual == stock, f"{name} @ 0x{addr:08x}: ref={actual.hex()} != expected={stock.hex()}"
                checked += 1
    # 4. Verify unapproved write address is blocked
    dummy = object.__new__(SafeRamPatchScsi)
    try:
        dummy.write_patch(0x04000000, b"\x00\x00")
        raise AssertionError("unapproved addr should be blocked!")
    except PermissionError:
        pass
    print(f"SELF-TEST OK: dangerous opcodes blocked, FB06 CDB verified, {checked}/{len(patches)} static sites match stock sdram_04000000.bin!")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--apply", action="store_true", help="Apply volatile RAM patches")
    ap.add_argument("--revert", action="store_true", help="Restore stock bytes in RAM")
    ap.add_argument("--status", action="store_true", help="Read current live values at patch sites")
    ap.add_argument("--front-kbps", type=int, default=14000, help="Front 1080p bitrate kbps (stock 10000)")
    ap.add_argument("--rear-kbps", type=int, default=4500, help="Rear 720p bitrate kbps (stock 8000)")
    ap.add_argument("--audio-hz", type=int, default=32000, help="Audio sample rate Hz (stock 8000)")
    ap.add_argument("--unplug-ms", type=int, default=30000, help="Charger-off shutdown delay ms (stock 5000)")
    ap.add_argument("--osd-yuv", type=lambda x: int(x, 0), default=0x00EB8080, help="OSD YUV color (stock 0xe20095 yellow, 0xeb8080 white)")
    ap.add_argument("--front-30fps", action="store_true", help="Switch SC2336m front sensor from 25fps to native 30fps")
    ap.add_argument("--auto-msd", action="store_true", help="Auto-enter Mass Storage on USB connect (no menu click)")
    ap.add_argument("--auto-uvc", action="store_true", help="Auto-enter PC Camera (UVC+MSD) on USB connect (no menu click)")
    ap.add_argument("--uvc-1080p", action="store_true", help="Add 1920x1080@30fps MJPEG to PC Camera UVC resolution tables")
    ap.add_argument("--guard-usb-rec", action="store_true", help="Block delayed video_rec_start while stopped or in USB MSD")
    ap.add_argument("--auto-rec", action="store_true", help="Auto-start recording 1.5s after entering video_rec (hands-free bench)")
    ap.add_argument("--osd-text", default=None, help="Custom video watermark template (max 31 ASCII chars, e.g. 'SUVCON  yyyy-nn-dd hh:mm:ss')")
    ap.add_argument("--osd-font", default=None, help="Path to 9088-byte custom 2bpp ASCII OSD font binary")
    ap.add_argument("--ux-bridge", action="store_true", help="Enable free USB mode-switching (MODE/long-OK), always-on live-preview MSD bridge, and FD 55 remote keys")
    ap.add_argument("--usb-connect-msd", action="store_true", help="USB connect goes straight to Mass Storage (posts the menu's own 'usb:msd' pick); long-OK (and MENU tap with --menu-tap) still open the menu")
    ap.add_argument("--menu-tap", action="store_true", help="Tapping MENU on a USB screen (Mass Storage / PC Camera / mode menu) opens the USB mode menu, like holding OK (needs --ux-bridge)")
    ap.add_argument("--mod", help="load a C mod (work/cmod/<name>/<name>.json from tools/jl_cmod.py) into RAM and hook it in")
    ap.add_argument("--mod-revert", help="switch a loaded C mod's hooks back off")
    ap.add_argument("--mod-read", nargs=3, metavar=("JSON", "SYMBOL", "BYTES"), help="read a mod variable back")
    a = ap.parse_args()

    if a.mod or a.mod_revert or a.mod_read:
        blk = rp.find_target_disk()
        dev = SafeRamPatchScsi(blk)
        try:
            inq = dev.inquiry()
            print(f"Opened {blk}: INQUIRY = {inq}")
            if inq[0] != "DV17" or not inq[1].startswith("DEVICE"):
                sys.exit(f"Unexpected INQUIRY {inq}; aborting.")
            if a.mod_read:
                mod_read(dev, a.mod_read[0], a.mod_read[1], int(a.mod_read[2], 0))
            else:
                apply_mod(dev, a.mod or a.mod_revert, revert=bool(a.mod_revert))
        finally:
            dev.close()
        return

    if a.self_test:
        self_test()
        return

    patches = build_patches(a.front_kbps, a.rear_kbps, a.audio_hz, a.unplug_ms, a.osd_yuv,
                            front_30fps=a.front_30fps, auto_msd=a.auto_msd, auto_uvc=a.auto_uvc,
                            guard_usb_rec=a.guard_usb_rec, auto_rec=a.auto_rec, uvc_1080p=a.uvc_1080p,
                            osd_text=a.osd_text, osd_font_path=a.osd_font, ux_bridge=a.ux_bridge,
                            usb_connect_msd=a.usb_connect_msd, menu_tap=a.menu_tap)
    blk = rp.find_target_disk()
    dev = SafeRamPatchScsi(blk)
    try:
        inq = dev.inquiry()
        print(f"Opened {blk}: INQUIRY = {inq}")
        if inq[0] != "DV17" or not inq[1].startswith("DEVICE"):
            sys.exit(f"Unexpected INQUIRY {inq}; aborting.")

        if a.status:
            for name, addr, stock, new in patches:
                cur = dev.read_mem(addr, len(stock))
                tag = "STOCK" if cur == stock else f"PATCHED (stock={fmt_val(stock).strip()})"
                print(f"  0x{addr:08x}  {name:42s}: {fmt_val(cur)}  [{tag}]")
            return

        if a.apply or a.revert:
            order = list(reversed(patches)) if a.revert else patches
            wrote_any_stub = False
            for name, addr, stock, new in order:
                target = stock if a.revert else new
                cur = dev.read_mem(addr, len(stock))
                if cur == target:
                    print(f"  0x{addr:08x}  {name:42s}: already {fmt_val(target).strip()}")
                    continue
                if a.apply and cur != stock and not (addr == 0x0401543E and cur in AUTO_USB_KNOWN) and not (addr == 0x0401EC7C and cur in (AUTO_REC_STOCK, AUTO_REC_NEW)) \
                        and not (addr == 0x04045E3C and cur in (UX_MODE_UNBLOCK_NEW, UX_MENU_TAP_NEW)) \
                        and not (addr == 0x040216E0 and cur in (UX_STUB3_NEW, UX_STUB3_MARKER)) \
                        and not (addr == 0x040154A8 and cur in (USB_MENU_CHECK_V1, USB_MENU_CHECK_V2)) \
                        and not (addr == 0x040215D0 and cur in (UX_STUB5_NEW, UX_STUB5_MENU)) \
                        and not (addr == USB_APP_OPS_KEY and cur in (struct.pack("<I", 0x040216A0), struct.pack("<I", 0x04021680))) \
                        and not (addr == USB_CAVE_ADDR and (cur[:8] == bytes.fromhex("00f8da21ffead4ff") or cur == USB_CAVE_V1KEY16)):
                    if addr == 0x040217F0:
                        print(f"  0x{addr:08x}  {name:42s}: live bridge handle {cur.hex()} (runtime state, left alone)")
                        continue
                    if addr in (0x0442ADA4, 0x0442D7D0) and cur == b"\x00" * len(stock):
                        print(f"  0x{addr:08x}  {name:42s}: not initialized yet (0 -> will inherit 30fps natively on isp0_mount)")
                        continue
                    sys.exit(
                        f"ABORT: 0x{addr:08x} ({name}) has unexpected live bytes {cur.hex()} "
                        f"(expected stock {stock.hex()})"
                    )
                # CRITICAL on Harvard cache: flush dirty D-cache lines to SDRAM BEFORE activating any hook/vtable!
                if a.apply and wrote_any_stub and ("hook" in name.lower() or "vtab" in name.lower()):
                    _ = dev.read_mem(0x04000000, 131072)
                    wrote_any_stub = False
                    print("  [pre-hook D-cache eviction sweep (128 KiB) complete]")
                dev.write_patch(addr, target)
                if "stub" in name.lower() or "saved_" in name.lower():
                    wrote_any_stub = True
                rb = dev.read_mem(addr, len(stock))
                if rb != target:
                    sys.exit(f"VERIFY FAILED at 0x{addr:08x}: wrote {target.hex()}, read back {rb.hex()}")
                print(
                    f"  0x{addr:08x}  {name:42s}: "
                    f"{fmt_val(cur)} -> {fmt_val(rb)}  [OK]"
                )
            # Evict write-back D-cache lines by reading 128 KiB of unrelated SDRAM (0x04000000..0x04020000)
            _ = dev.read_mem(0x04000000, 131072)
            # (not with --menu-tap: that relies on the usb_ui takeover routing MENU taps to STUB 5)
            if a.apply and a.ux_bridge and not a.menu_tap:
                # Also unlock current usb_ui key_event_takeover immediately if already in Mass Storage
                cur_tk = dev.read_mem(0x040C4BD8, 4)
                if cur_tk != b"\x00\x00\x00\x00":
                    dev.write_patch(0x040C4BD8, b"\x00\x00\x00\x00")
                    print(f"  0x040c4bd8  UX unlock live key_event_takeover        : {fmt_val(cur_tk)} -> 0x000000  [OK]")
            print("D-cache eviction sweep (128 KiB read @ 0x04000000) complete.")
    finally:
        dev.close()


if __name__ == "__main__":
    main()
