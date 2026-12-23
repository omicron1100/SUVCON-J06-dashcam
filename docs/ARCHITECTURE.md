# SUVCON Dashcam (JieLi DV17 / AC57xx) — Architecture & Reverse-Engineering Reference

This document records all hardware-verified findings from disassembling and live-probing the **SUVCON 3-channel dashcam** (`N3J6-20240904`, JieLi AC57xx / DV17).

---

## 1. Hardware & Sensor Reality

- **SoC:** JieLi **AC57xx** (DV17 family, dual-core `pi32v2` 16/32-bit ISA).
- **SPI NOR Flash:** Puya **P25Q16H** (JEDEC `0x856015`, 2 MiB = `0x200000`, 4 KiB sectors).
- **Stock Firmware ID:** `N3J6-20240904` (app built Sep 3 2024; `uboot.boot` v2.2.4 built Mar 17 2022).
- **Live Camera Sensors (verified in SDRAM & over I2C):**
  1. **Front (`video0`, MIPI CSI):** SmartSens **SC2336m** (`1920×1080`, `camera_device_info` @ `0x040c6170`).
     - Stock firmware configures `SC2336m` at 25 fps (`VTS = 0x0618` / `1560`). Writing `VTS = 0x0514` (`1300`) via I2C registers `0x320e = 0x05, 0x320f = 0x14` + updating sensor table fps (`0x040c61b8`, `0x040c61c2`) yields true native **30.0 fps**.
  2. **Cabin (`video1`, DVP):** GalaxyCore **GC0308** (VGA native, upscaled to `1280×720` in firmware).
  3. **Rear (`video3`, TRRS jack):** USB UVC camera (`uvc0,0`).
  4. **Unused compiled-in sensor driver (`GC2053`):** The firmware also embeds a `GC2053` driver (`0x04021490..0x04021937`, `camera_device_info` @ `0x040c60d8`). **Critical cold-boot finding:** both `isp0` sensor probe loops (`0x0404d0b0` and `0x0405d586`) check `sensor_info.id == 0xFF` and probe `GC2053` **before** `SC2336m`. Setting `0x040c60e0 = 0xFE` and `0x04021490 = return -1` (`10 3f 80 00`) cleanly skips `GC2053` on cold boot and turns `0x04021490..0x04021937` (1,192 bytes) into a 100% unreachable, safe **code cave**.
- **Display & Framebuffers:**
  - 432×240 LCD.
  - `fb0`: 8-bit indexed OSD UI layer (`432×240` = 103,680 B, live buffer pointer discovered via `jl_screen_preview.py`), rendered with 256-color palettes from `res_res/menu.res`.
  - `fb1`: live YUV420 camera preview layer underneath `fb0`.
- **USB PIDs:**
  - Mass Storage: `1224:2725` (`DV17 DEVICE V1.00`) — SD card + full `UBOOT2.00` vendor SCSI handler.
  - PC Camera: `1224:2825` (`USB CAMERA`) — UVC 1.00 MJPEG webcam.

---

## 2. SPI NOR Flash Layout & Container Formats

All encrypted headers/blocks use JieLi's CRC16-CCITT LFSR stream cipher `ENC` with default key `0xFFFF`, and **CRC16/XMODEM** (`poly=0x1021, init=0x0000`).

| Flash Offset | Size (Bytes) | Partition / File | Format & Integrity Checks |
|---|---|---|---|
| `0x000000` | `0x001000` | SYDFS Directory | 32B header + 7×32B entries, each 32B block `ENC(0xFFFF)`. `header_crc = crc16(hdr_dec[2:32])`, `list_crc = crc16(raw_entries)` |
| `0x001000` | `45,926` | `uboot.boot` | `BANKCB` container (master @ `0x03f02400`, bank 0 @ `0x03f02800`); each 16B header & data block individually `ENC(0xFFFF)` |
| `0x00d000` | `24,576` | `ver.bin` | Plaintext runtime code/tables (exported FreeRTOS symbols, sine/jump tables) |
| `0x013000` | `8,192` | `cmd_zone` | Early boot config (`JL_AC5X.BFU`, `PG5`, `PH13`), hardcoded flash offsets (`0x13000`, `0x8f000`, `0x109000`), backup SYDFS directory @ `+0x200`, upgrade state |
| `0x015000` | `497,266` | `sdram.apu` | 16B header (`ENC(0xFFFF)`) + single raw LZ4 block (`ENC(0xFFFF)` restarted every 32 KiB) → **817,416 B** loaded at `0x04000000`. Stock `data_crc = 0xf089` = `crc16_xmodem(hdr_dec + lz4_dec)` |
| `0x08f000` | `498,087` | `res.res` | Nested SYDFS (16 files, 32B-aligned payloads starting at `0x400`): `isp_cfg_1..5.bin`, `scr_scene_1..5.bin`, `awb.bin`, `flash_cfg.bin`, `ascii.res`, `ly.sty`, `menu.res`, `str.res` |
| `0x109000` | `252,121` | `audlogo.res` | Nested SYDFS (16 files): `ani.pic` (`RU21` with 2 raw JPEGs @ `0x458` boot & `0x7145` shutdown), `ani.sty`, `ani.str`, 13 `.adp` ADPCM sound clips |
| `0x147000` | `0` | `__zone2.zon` | End marker; ~733 KiB free flash follows (VM settings live near end of 2 MiB flash) |

Round-trip unpacking ([tools/jl_unpack.py](../tools/jl_unpack.py)) and repacking ([tools/jl_repack.py](../tools/jl_repack.py)) are byte-for-byte verified against the factory dump.

---

## 3. Bootloader Checks (`uboot.boot`) & Exact-Size / Exact-CRC GF(2) LZ4 Technique

Disassembling `uboot_0_03f02800.bin` (`0x03f06f76..0x03f0756c`) revealed two strict requirements for loading `sdram.apu`:

1. **Exact SYDFS CRC16:** `uboot` computes hardware CRC16-XMODEM over `hdr_dec + payload_dec` (`sydfs_entry.size` = `497,266` bytes) and verifies it against `sydfs_entry.data_crc` (`0xf089`).
2. **Exact LZ4 Consumed Length:** `uboot` runs an inlined `LZ4_decompress_fast(src, 0x04000000, 817416)` and **strictly checks `consumed_bytes == sydfs_entry.size - 16`** (`0x03f07566: if (r4 != r2) goto 0x03f08704`).

Unlike `res.res` (where trailing padding + 2 CRC-forcing bytes work trivially because the inner SYDFS reader stops at the last file offset), **`sdram.apu` cannot have trailing padding bytes**.

### How `tools/jl_sdram_patch.py` Keeps Sector 0 & `cmd_zone` 100% Untouched

To flash custom code strictly inside `0x015000..0x08f000` without ever erasing Sector 0 or `cmd_zone`:

1. **Compress smaller than stock:** `LZ4_compress_HC(level=12)` compresses the 817,416 B patched SDRAM image to `494,333` B (`2,917` B smaller than the stock `497,250` B LZ4 payload).
2. **Grow to exact length (`497,250` B):** `grow_lz4_to_exact_size()` parses the LZ4 token stream and selectively converts/splits short matches into literals until the encoded stream length equals `497,250` B down to the exact byte.
3. **Solve for exact stock CRC16 (`0xf089`) over GF(2):** `force_lz4_crc16_via_alt_offsets()` locates ~64 LZ4 sequences near the end of the stream whose matched bytes appear at an **alternate non-overlapping offset** within the 64 KiB LZ4 sliding window. Changing a match offset keeps the decompressed output 100% identical and keeps the compressed byte length unchanged, while XORing a known 16-bit delta into the CRC16-XMODEM. Gaussian elimination over $\text{GF}(2)^{16}$ finds a subset of offset flips that hits `0xf089` exactly.
4. **Triple verification:** Verified against C `liblz4` (`LZ4_decompress_fast` consumed == `497,250` B), pure-Python `jl_unpack.lz4_block_decompress`, and full-image `jl_repack.verify_image()`.

---

## 4. USB `UBOOT2.00` Vendor SCSI Protocol & Custom `FD 55` Extension

In `mass_storage_run` (`0x040290e4`), before standard SCSI dispatch (`0x0402965c`), the app invokes the vendor SCSI handler via a writable RAM data vtable at `0x04085e84` (stock pointer: `0x040393d0`).

### Built-In Vendor SCSI Commands

| CDB Prefix | Handler Addr | Purpose |
|---|---|---|
| `FC 0A` | `0x04039434` | Select/query online storage device (returns memory type + JEDEC ID `85 60 15`) |
| `FC 14` | `0x04039460` | Get USB transfer buffer size |
| `FD 05 <be32 addr> <be16 len>` | `0x040394e0` | Read SPI NOR flash |
| `FD 07 <be32 addr> <be16 len>` | `0x040394c0` | Read live SDRAM / memory (up to 32 KiB chunks) |
| `FB 00 <be32 addr>` | `0x0403948a` | Erase 64 KiB flash block (`ioctl 0xc9`) |
| `FB 01 <be32 addr>` | `0x0403955e` | Erase 4 KiB flash sector (`ioctl 0xc8`) |
| `FB 02` | `0x0403957e` | Erase entire flash chip (`ioctl 0xca`) — **never use** |
| `FB 04 <be32 addr> <be16 len>` | `0x040395b8` | Write SPI NOR flash (first `0xFB` auto-unlocks flash write-protect via `dev_ioctl(spiflash, 0xd, 0)` @ `0x040393ec`) |
| `FB 06 <be32 addr> <be16 len>` | `0x04039622` | Write live SDRAM |
| `FB 08 <be32 addr>` | `0x04039648` | Call arbitrary RAM address (`call r0`) |

### Custom `FD 55` Remote Key Injection (`STUB 4` @ `0x04021790`)

The UX bridge redirects `0x04085e84` → `0x04021790` (`STUB 4`), which intercepts CDB `FD 55 <key_val> <key_ev>` and posts a `SYS_KEY_EVENT` directly into the app's FreeRTOS event queue via `sys_event_notify` (`0x04009448`), replying with a 4-byte `"OK\0\0"` SCSI DATA-IN ACK. All other CDBs tail-call stock `0x040393d0`.

Physical buttons (left to right): **POWER, OK, LEFT, MENU, RIGHT**. MENU = `15` was measured on-camera (temporary key
logger on the `usb_ui` onkey); the others match [tools/jl_screen_preview.py](../tools/jl_screen_preview.py)'s `KEYS`
table. Key `16` (SDK `KEY_MODE`) exists in firmware but no button sends it (FD 55 can).

| Key | `key_val` | `key_ev` | Action |
|---|---|---|---|
| `OK` | `0x0d` (13) | `0` (click) | Select / start-stop recording |
| `LONG_OK` | `0x0d` (13) | `1` (long) | Open USB Mode menu (via `STUB 3`) |
| `MENU` | `0x0f` (15) | `0` | Settings menu; on the Mass Storage / PC Camera screens: open the USB Mode menu (v7) |
| `KEY_MODE` (no button) | `0x10` (16) | `0` | Cycle modes; in `usb_app` falls through to `video_rec` |
| `LEFT` / `LONG_LEFT` | `0x26` (38) | `0` / `1` | Navigate up |
| `RIGHT` | `0x28` (40) | `0` | Navigate down |
| `POWER` | `0x0c` (12) | `0` / `1` | Screen toggle / long = power off |

The MENU button only sends clicks (no long-press event). The first press after the backlight has gone dark only
wakes the screen.

### Harvard I-Cache / D-Cache Rule for Live SDRAM Patching

`AC57xx` has split instruction and data caches (write-back D-cache, separate I-cache):
- Writing instructions via `FB 06` lands in D-cache; a **64 KiB read sweep** (`jl_ram_patch.py`) evicts dirty D-cache lines into SDRAM.
- Always write new stubs/data **before** hooking callers, and prefer **data-table hooks** (like `0x04085e84` or `0x040c59d4`) over hot-code hooks when live-patching running firmware to avoid stale I-cache lines.

---

## 5. Complete `sdram_04000000.bin` Patch Map & `GC2053` Code Cave

### A. Static Parameter & Table Patches

| Address | Size | Stock | Custom Default | Description |
|---|---:|---|---|---|
| `0x0401d23c` | 2 B | `8000` | `4500` | Cabin 720p H.264 bitrate (`video_rec_get_abr`, kbps) |
| `0x0401d244` | 2 B | `10000` | `14000` | Front 1080p H.264 bitrate (`video_rec_get_abr`, kbps) |
| `0x0401e046` | 2 B | `8000` | `32000` | Audio sample rate (`start_video_rec0`, Hz) |
| `0x0401e2bc` | 2 B | `8000` | `32000` | Audio sample rate (`start_video_rec1`, Hz) |
| `0x0401e5dc` | 2 B | `8000` | `32000` | Audio sample rate (`start_video_rec3`, Hz) |
| `0x0401fd2c` | 2 B | `8000` | `32000` | Audio sample rate on rollover (`rec1`, Hz) |
| `0x0401fe8a` | 2 B | `8000` | `32000` | Audio sample rate on rollover (`rec0`, Hz) |
| `0x0401ff92` | 2 B | `8000` | `32000` | Audio sample rate on rollover (`rec3`, Hz) |
| `0x04046f04` | 2 B | `5000` | `15000` | Charger-off auto-shutdown delay (ms) |
| `0x0401c73a` | 4 B | `0x00e20095` | `0x00eb8080` | OSD YUV color (`photo`: yellow → pure white) |
| `0x0401e0fa` | 4 B | `0x00e20095` | `0x00eb8080` | OSD YUV color (`start_video_rec0`) |
| `0x0401e358` | 4 B | `0x00e20095` | `0x00eb8080` | OSD YUV color (`start_video_rec1`) |
| `0x0401e664` | 4 B | `0x00e20095` | `0x00eb8080` | OSD YUV color (`start_video_rec3`) |
| `0x040c61b8` | 2 B | `25` | `30` | `SC2336m` sensor table `fps1` |
| `0x040c61c2` | 2 B | `25` | `30` | `SC2336m` sensor table `fps2` |
| `0x040c3d00` | 28 B | 3 slots (≤720p) | 4 slots (+1080p) | UVC `default_res` table (`1920×1080`, `1280×720`, `640×480`, `320×240`) |
| `0x040c45e0` | 28 B | 3 slots @ 25 fps | 4 slots @ 30 fps | UVC `usb_app` capability table (`1920×1080 @ 30` etc.) |
| `0x0401e0ac`, `0x0401e30e`, `0x0401e628` | 4 B × 3 | `0x040c7540` | `0x04021880` | OSD watermark string pointers (`rec0`/`rec1`/`rec3`) |
| `0x040bee80` | 9,088 B | Stock ASCII font | Kenney Mini Sq. Mono | 71 × 128 B 2bpp hardware OSD ASCII glyphs |
| `0x040c60e0` | 4 B | `0x000000ff` | `0x000000fe` | Disable unused `GC2053` sensor cold-boot probe |

*(Supported hardware ADC rates in `dv17_adc_set_sample_rate` @ `0x0406a144`: `8000`, `11025`, `12000`, `16000`, `22050`, `24000`, `32000`, `44100`, `48000` Hz. Patch values `<= 32000` fit signed 16-bit immediates cleanly.)*

### B. `GC2053` Code Cave Map (`0x04021490..0x04021937` — 1,192 Bytes)

| Cave Address | Size | Component | Source / Hook Caller |
|---|---:|---|---|
| `0x04021490` | 4 B | `GC2053_check` kill (`return -1`) | Belt-and-suspenders guard (`10 3f 80 00`) |
| `0x040214a0` | 134 B | **`STUB 2`**: Reuse MSD bridge / clean UVC switch | Compiled from [`c_patches/stub2_usb_start.c`](../c_patches/stub2_usb_start.c); hooked at `0x04015534` |
| `0x040215d0` | 12 B | **`STUB 5`**: `usb_ui` click-only key filter | Data ptr hook at `0x040c59d4` (prevents long-OK release from re-triggering) |
| `0x040215e0` | 90 B | **`STUB 1`**: Keep MSD bridge alive on `usb_app` exit + UVC OTG fix | Compiled from [`c_patches/stub1_usb_close.c`](../c_patches/stub1_usb_close.c); hooked at `0x0401544a` |
| `0x04021650` | 36 B | **`STUB 6`**: Close bridge cleanly on physical USB unplug (`usb0` out) | Compiled from [`c_patches/stub6_usb_offline.c`](../c_patches/stub6_usb_offline.c); hooked at `0x04045fe2` |
| `0x04021530` | 52 B | **MENU-tap stub** (v7): MENU click in `usb_app` → 50 ms `sys_timeout` → post long-OK | Data ptr hook: `usb_app` ops+4 `0x040827d8` (`0x04015546` → `0x04021530`) |
| `0x040216e0` | 80 B | **`STUB 3`**: Long-OK → switch to `usb_app` mode menu; v7 sets intent data = `"usb_app"` = "user asked for the menu" | Hooked at `0x04045f46` |
| `0x04021730` | 78 B | **USB cave** (v7): auto-OK timer arm (`0x04021730`), auto-OK callback (`0x04021744`), `post_key(key, ev)` (`0x0402175a`); `0x0402174c` unused | Reached from `0x040154ac` |
| `0x04021790` | 78 B | **`STUB 4`**: `FD 55` remote key SCSI wrapper | Data vtable hook at `0x04085e84` |
| `0x040217f0` | 4 B | `SAVED_USB_SLAVE` handle slot (init `0`) | Shared static state for `STUB 1`, `STUB 2`, `STUB 6` |
| `0x04021818` | 52 B | One-shot `SC2336m` `VTS = 0x0514` (30 fps) I2C writer | Hooked at `SC2336_set_ae` epilogue `0x04021dd6` |
| `0x04021850` | 26 B | `video_rec_start` USB/STOP guard stub | Hooked at `0x0401dec8` |
| `0x04021880` | 32 B | Custom OSD watermark ASCII buffer (`"yyyy-nn-dd hh:mm:ss\0"`; any template up to 31 chars) | Referenced by `0x0401e0ac`, `0x0401e30e`, `0x0401e628` |

Additional UX hooks outside the cave:
- `0x0401543e` (2 B) + `0x040154a8` (8 B, unused `0x20003` debug path), v7 **USB connect → Mass Storage**: in
  `usb_app`'s `0x20001` ("show menu") handler, intent data `0` (every `usb0` online path: hot-plug `0x04045f0c`,
  power-on-while-plugged `0x04045cf0`) arms a 1 s one-shot `sys_timeout_add` (`0x0400dd98`) whose callback posts an OK
  click via `sys_event_notify` (`0x04009448`); the menu then picks its first item, Mass Storage, exactly like a real
  press (storage screen + `{0x20002, "usb:msd"}`). Non-zero data (from `STUB 3`) stays on the menu. Starting MSD
  directly from `usb_app` (first attempt) left a black screen or the menu showing, because only `usb_ui` draws the
  storage screen. Key events cannot be posted from inside key dispatch (`sys_event_notify` drops them while
  `b[0x040c4bd6] & 6`), hence the timers.
- `0x04045e3c` (6 B → NOPs): Allow `KEY_MODE` while inside `usb_app`.
- `0x04045e80` (4 B → NOPs): Let `KEY_MODE` fall through from `usb_app` into `video_rec`.

### C. Root Cause & Fix: PC Camera 3-Second Disconnect Bounce-Back (`"disconnect usb 3s"`)

When switching from the kept-alive Mass Storage bridge into **PC Camera** (UVC), two subtle bugs occurred in stock `usb_slave` teardown:
1. **In-flight SCSI reset (`0x0402cf04`):** Closing `usb_slave` immediately while the host still had an active SCSI/FD 55 packet hit a 0.5 s ISR spin timeout that hard-reset the CPU. Adding `os_time_dly(15)` (150 ms) in `STUB 2` lets the USB host complete the SCSI status stage cleanly before `server_close`.
2. **Forced 3-second OTG disconnect (`0x0402c8fe`):** `usb_server_slave_close` (`0x04037676`) calls `usb0_stop` (`0x0402c8fe`), which logs `"disconnect usb 3s\n"` and writes `USB0_OTG_STATE (0x040c7c10) = 0x12` (forced offline) and `USB0_OTG_DELAY (0x040c7c18) = 100` (100 × 30 ms timer ticks at `0x04029c3e`). Three seconds later, even though USB was still plugged in, the OTG timer fired `DEVICE_EVENT_OUT` + `DEVICE_EVENT_IN`, killing PC Camera and bouncing back to the USB mode menu!
   - **Fix (in `stub1_usb_close.c` & `stub2_usb_start.c`):** Immediately after `server_close` returns, if `USB0_OTG_STATE == 0x12`, reset `USB0_OTG_STATE = 2` (`SLAVE_ONLINE`), `USB0_OTG_DELAY = 0`, and `USB0_OTG_OFFLINE_CNT (0x040c7c22) = 0`. Real physical USB unplugs still trigger `DEVICE_EVENT_OUT` and clean up `SAVED_USB_SLAVE` via `STUB 6`.

---

## 6. UI & Media Resource Formats

### A. `res_res/str.res` (`RU21` RLE Menu String Bitmaps)
- Header (`0x1c` B): starts with `RU21` magic (`open_str_file` @ `0x04036c50` only checks the magic, ignoring the header CRC at `0x0c`).
- Record table: **1,720 × 20-byte records** (`8 languages × 215 strings`: `zh=0`, `ja=215`, **`en=430`**, `fr=645`, `de=860`, `it=1075`, `es=1290`, `ru=1505`):
  ```
  { u16 hdr_crc, u16 data_crc, u16 1, u16 id, u16 w, u16 h, u32 size, u32 off }
  ```
  - `hdr_crc = crc16_xmodem(rec[2:20])`, `data_crc = crc16_xmodem(rle_blob)` (verified with 4 retries by string reader `0x040648c0`; buffers are `malloc`ed per string, so widths can change freely).
  - **RLE codec:** byte `> 0xC0` repeats the next byte `(b & 0x3F)` times; otherwise literal. Decodes to `ceil(h / 8)` column pages × `w` bytes (bit 0 = top pixel, `1` = foreground, `0` = transparent).

### B. `res_res/ascii.res` (Live Numeric UI Font)
- 16 px variable-width 1bpp column-paged bitmap font (`{w, nbytes, off_be16}` per glyph), used for dynamic clocks/timers on the LCD (separate from `str.res`).

### C. Hardware 2bpp Video Watermark Font (`sdram_04000000.bin` @ `0x040bcf80`)
- Total size: `17,024` B (`0x4280`):
  - `0x040bcf80..0x040bee80`: 31 GB2312 Chinese province glyphs (`32×32 @ 2bpp`, 256 B each).
  - `0x040bee80..0x040c1200`: **71 ASCII glyphs** (`16×32 @ 2bpp`, 128 B each, total **9,088 B**), indexed by charset string at `0x040bcf26`:
    ```
    0123456789/:- ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz!"#$%
    ```
- **Bit packing:** 16 row-pairs (`y = 2r`, `y = 2r + 1`), 8 bytes per row-pair (`bx = 0..7`):
  - Low nibble (`x = 2*bx`): `bits[1:0] = pixel(x, 2r)`, `bits[3:2] = pixel(x, 2r+1)`.
  - High nibble (`x = 2*bx + 1`): `bits[1:0] = pixel(x, 2r)`, `bits[3:2] = pixel(x, 2r+1)`.
  - Palette values: `0` = transparent, `1` = black outline, `2` = foreground color, `3` = foreground color 2.

### D. `audlogo.res` (Boot/Shutdown Logos, Multi-Frame Animations & Sounds)
- Packed as a standard `respack` (`252,121 B` stock slot at `0x109000..0x147000`, stock CRC16 `0x126e`, 0 B stock slack).
- `ani.sty`: UI layout & animation timeline (`576 B` stock; expanded dynamically by `tools/jl_ani_video.py` for multi-frame animations — see §6.F).
- `ani.pic`: `RU21` container holding Page 0 (boot logo / animation frames, stock 1 JPEG = `26,805 B` @ `0x458`) and Page 1 (shutdown logo, stock 1 JPEG = `22,068 B` @ `0x7145`).
- `ani.str`: minimal `28 B` string stub.
- 13 headerless low-nibble-first 4-bit IMA-ADPCM `.adp` clips. Only `poweron.adp`, `poweroff.adp`, and `olight.adp` are ever played by the firmware; the other 10 (`~175 KB`) can be replaced with 64 B of silence (`--shrink-unused`) to free space for longer 32 kHz audio and multi-frame boot video.

### E. Boot Animation via `boot.mov` (Experimental — Superseded by §6.F)
`boot_onchange` (`0x040139a4`) plays `mnt/spiflash/audlogo/boot.mov` with `video_dec` if the file exists
(otherwise it shows the `ani.sty` + `ani.pic` animation described in §6.F). `off_onchange` (`0x04013928`) does the same for `off.mov`.
A playable file must satisfy all of the following (each one was found by an on-camera failure):

| Requirement | Why |
|---|---|
| JieLi 512-byte `mov_pkg` header with `"JKLJ"` at offset 44, frames from offset 512 | `mov_unpkg` (`0x0403da46`) rejects anything else |
| `[len][SPS] [len][PPS] [len][IDR]` in-band at every keyframe | `mov_unpkg` does not feed `avcC` to the decoder |
| `pic_order_cnt_type == 0` | SW SPS parser (`0x0404b8ea`) reads `log2_max_poc_lsb` unconditionally |
| No VUI in the SPS | SPS parser expects `rbsp_stop_one_bit` right after the VUI flag |
| **No 8×8 / sub-8×8 P partitions** (x264 `partitions=none`) | HW decoder only handles what the camera encoder emits; otherwise every P-frame is macroblock garbage while IDRs look fine |

Bit readers used by the SW parameter-set parser: `u(n)` = `0x0404b152`, `ue()` = `0x0404b184`,
`se()` = `0x0404b1f6`. Slice headers are parsed by the hardware. `tools/jl_boot_anim.py` also rewrites
the SPS / P-slice headers to the camera encoder's exact layout (7-bit `frame_num`, 8-bit POC LSB,
`max_num_ref_frames=1`, explicit `num_ref_idx_active_override_flag=1`), with self-checks that the
rewrite is lossless (pixel-identical ffmpeg decode). That alone was **not** sufficient: `partitions=none` was the fix.

**Stock shutdown-hang bug exposed by `boot.mov`:** `boot_mov_event_cb` (`0x04013978`) closes `video_dec`
when the clip ends but never clears its handle at `[0x04428cd0+324]`. `off_onchange`'s busy query
(`0x04013958`) returns 1 while that slot is non-zero, so the power-off screen hangs forever. Stock
units never ship a `boot.mov`, so this is latent. Fixed by the static patch
`"off UI: ignore stale boot.mov handle"` (`0x04013962`: `r0 = 1` → `r0 = 0`); this firmware has no `off.mov`.
Verified on camera: with the handle stale (`[0x04428e14] = 0x04568fc0` after a boot.mov boot), shutdown completed normally.

**Boot-time display window (unresolved; boot.mov is not shipped):** a conformant `boot.mov` that plays
cleanly from the SD card still showed a black screen at boot. Live RAM after boot confirmed that `play_mov`
(`0x04013774`) succeeded: the JPEG layout was hidden via `ui_hide(0x04e049d5)` at `0x040139f0`, and the
decoder server was opened and later closed by the end/error callback. Most likely cause: `play_mov`'s
`video_dec` start request (cmd 1) leaves the display window halfwords `{left, top, width, height}` at
`req+0..7` as 0, and the decoder copies them into its `0x40045601` ioctl (`0x0403aa88`). Playback mode
also sends 0 (its request at `0x04428cd0+0x242c` is memset), but by then the record app's preview has set
`fb1` to `0,0,432,240`; at boot nothing has. Untested fix (needs an SPI programmer as a safety net,
because it runs before USB): at `0x0401378c` replace `46 20 47 20 d0 e9 09 60 d0 e9 01 60` with
`c7 ff b0 01 f0 00 46 20 86 22 86 23` (`r7 = 0x00F001B0; r6 = 0; [sp+8] = r6; [sp+12] = r6`), so that
`d[sp+20] = r7_r6` at `0x040137e8` writes width 432 / height 240. Other `play_mov` details: the server
config is `{"video_dec", 10240, 0x100000}` (playback uses `0x96000` / `0x600000`). The `video_dec_server`
ops are open `0x0403b81a` and close `0x0403b8ca`, with the request switch at `0x0403adc6` (mov start
`0x0403a8d0`). The extension check uses `fget_name`, which the `sdfile` (SPI-flash) fs implements at
`0x0402f786`.

### F. Native Multi-Frame Boot Video (`ani.sty` + `ani.pic` + `poweron.adp`) — Recommended & Verified
Unlike `boot.mov` (§6.E), the stock UI engine natively supports **multi-frame JPEG animations** on `ani.sty` Page 0 paired with synchronized `poweron.adp` audio—requiring **zero `sdram.apu` code edits** (100% inside `audlogo.res`, flashed safely via `tools/jl_flash_res.py`). Implemented in `tools/jl_ani_video.py` and verified live on hardware (`12.05 fps`, 39 ticks / 33 deduplicated JPEGs + 32 kHz audio).

#### 1. `ani.sty` Binary Layout & Loader Verification (`0x0400d336`)
- **File header (`0x00..0x17`, 24 B):**
  - `0x0c..0x0f`: `u32 total_pages_size = len(sty) - (0x18 + npages * 20)` (stock `0x200`; updated when Page 0 grows).
  - `0x11`: `u8 npages` (`2`: Page 0 = boot, Page 1 = power-off).
  - Bytes `0x00..0x07` (build stamp/ID) are not checksummed by the loader.
- **Page directory (`0x18..0x2b` Page 0, `0x2c..0x3f` Page 1; 20 B each):**
  ```
  struct {
      u32 page_off;     // file offset of page body (Page 0 = 0x40)
      u32 page_size;    // total bytes malloc'd for page (INCLUDES trailing reloc table; stock 0x100)
      u32 reloc_off;    // file offset of relocation table (page_off + page_size - reloc_size)
      u16 reloc_size;   // relocation table bytes (stock 0x14 = 10 × u16)
      u16 page_crc16;   // CRC16-XMODEM over sty[page_off : page_off + page_size]
      u16 reloc_crc16;  // CRC16-XMODEM over sty[reloc_off : reloc_off + reloc_size]
      u16 entry_crc16;  // CRC16-XMODEM over entry[0:14]
  };
  ```
  - **All three CRC16s are strictly enforced** by the page loader at `0x0400d336` (retried 10 times, logging `"ui_file_crc_err"` on failure). If Page 0 fails any CRC, the firmware silently skips the boot screen and `poweron.adp` while Page 1 (shutdown) continues to work.
  - Because `0x0400d3ec` dynamically `malloc`s `page_size` bytes and `0x0400d470` adds the heap base address to each non-zero `u32` listed in the relocation table, Page 0 can grow cleanly with no hardcoded size limit.
- **Expanding `UI_CTRL_ANIMATION` (`p0 + 0x50`, widget ID `0x0d525e5c`) without moving existing relocations:**
  - `p0[0x60..0x61]`: `u16 loops` (`1`).
  - `p0[0x64..0x67]`: `u32 period_ms` (frame interval in ms; e.g., `83` for ~12 fps, `67` for ~15 fps, up to `15000` for static logos).
  - `p0[0x68..0x6b]`: relocated `u32` offset to the frame list `{ u16 num_frames; u16 pic_id[num_frames]; }` (stock `0x0094` holds `{1, 1}`).
  - To expand from 1 frame to `N` frames cleanly: leave `p0[0x00..0xeb]` intact, append `{ u16 N, u16 pic_id[0..N-1] }` (zero-padded to 4-byte alignment) at `p0 + 0xec`, set `p0[0x68] = 0x00ec`, place the unchanged 20-byte relocation table (`0x5c, 0x68, 0x6c, 0x44, 0x48, 0x4c, 0x28, 0x30, 0x34, 0x18`) at the new end of `p0`, update Page 0's `page_size`/`reloc_off` + all 3 CRC16s, and shift Page 1 down updating its `page_off`/`reloc_off`/`entry_crc16`.
- **Playback state machine (`0x04066362` & `0x040663c2`):**
  - On `FIRST_SHOW`, `pic_id[0]` is drawn immediately and a periodic timer of `period_ms` is armed.
  - Each tick (`0x040663c2`) increments `cur_frame` and redraws `pic_id[cur_frame]`. Repeating a `pic_id` across consecutive ticks holds that frame at **0 extra flash bytes**.
  - When `cur_frame == num_frames`, `cur_loop` increments; once `cur_loop == loops`, the timer is deleted and `ON_CHANGE_RELEASE (0x0b)` is dispatched, closing the boot screen and transitioning straight into live recording / USB mode.

#### 2. `ani.pic` (`RU21`) Multi-Image Page Layout
- **File header (`0x00..0x1f`, 32 B):** `b"RU21"`, `0x00010101`, `u32 npages = 2`, `u32 hdr_crc` (ignored), `{u32 0, u32 p0_off = 0x20}`, `{u32 1, u32 p1_off}`.
- **Per-page block (starting at `base`):**
  1. `base + 0x00` (12 B): palette table ref `{ u32 base+0x18, u16 1, u16 0x0054, u32 0 }`.
  2. `base + 0x0c` (12 B): image table ref `{ u32 base+0x24, u16 K, u16 0x0050, u32 0 }` (`K = 1..255` unique images).
  3. `base + 0x18` (12 B): palette descriptor `{ u32 0x100, u32 pal_data_off, u32 0x400 }` where `pal_data_off = base + 0x24 + K * 20`.
  4. `base + 0x24` (`K × 20 B`): image records (`j = 0..K-1`, matching 1-based `pic_id = j + 1`):
     ```
     struct {
         u16 hdr_crc;   // CRC16-XMODEM over rec[2:20]
         u16 data_crc;  // CRC16-XMODEM over raw JPEG payload
         u16 flags;     // 0x0000
         u16 fmt_id;    // 0x5c00 | (j + 1)  (0x5c = JPEG format, low byte = 1-based pic_id)
         u16 w, h;      // 432, 240
         u32 size;      // JPEG byte length
         u32 off;       // absolute file offset of JPEG payload
     };
     ```
  5. `pal_data_off` (`0x400` B): 1024-byte palette (copied from stock `ani.pic`).
  6. `pal_data_off + 0x400`: concatenated JPEG payloads.
- **JPEG decoder requirements:** Standard baseline JFIF (`SOF0` `FFC0`, non-progressive), `432×240`, `yuvj420p` (`2x2, 1x1, 1x1` chroma), default Annex K Huffman tables (`FFC4`), stripped of `COM`/`APP1..15` metadata (`ffmpeg -c:v mjpeg -pix_fmt yuvj420p -huffman default`).

#### 3. Audio/Video Synchronization & Space Budget
- `boot_onchange` (`0x040139c4`) starts `poweron.adp` via `sys_timeout_add(..., 300)` — **300 ms after Page 0 appears** — and stops it on `ON_CHANGE_RELEASE`.
- `tools/jl_ani_video.py` automatically aligns A/V: if the source audio begins with `>= 300 ms` of silence, it trims `300 ms` from the audio start (`0 ms` offset); otherwise it trims the leading silence and prepends enough `pic_id[0]` hold ticks to cover the remainder of the `300 ms` delay.
- Inside the `252,121 B` `audlogo.res` slot (with the 10 unused `.adp` clips shrunk to 64 B each), preserving 32 kHz `poweroff.adp` (`~35 KB`), `olight.adp` (`5.6 KB`), and Page 1's shutdown JPEG (`~23 KB`) leaves **`~185 KB` shared between `poweron.adp` and Page 0's deduplicated JPEGs** (e.g., `~43 KB` for 2.7 s of 32 kHz audio + `~140 KB` for ~33 crisp `432×240` JPEGs).

---

## 7. Hidden SD-Card Features & Factory Defaults Table

- **Debug Event Logger (`0x04007b08`):** Creating an empty `LOG/SD_PRINTF.BIN` file on the SD card instructs the firmware to dump runtime logs to `LOG/LOG****.TXT`.
- **Plain-Text Config / RTC Engine (`0x04014204`):** Placing `config.bin` at the SD root sets the RTC clock (`time:YYYY/MM/DD HH:MM:SS;`) and any of the 42 `db_cfg` settings (Unix LF endings, line 0 header without `:` or `;`, `<key>:<value>;` lines, terminated by `@`). The firmware does **not** delete `config.bin` after reading it.
- **Factory Defaults Table (`db_cfg` @ `0x04095de8`):** 42 × 12-byte entries `{name_ptr, bits, default}`, with setter dispatch at `0x040c3344`. Notable defaults: `kvo` (`0x04095eb4`, button beep = `1`), `cyc` (`0x04095e54`, loop minutes = `1`), `pro` (`0x04095ee4`, screensaver = `60` s), `wdr` (`0x04095e0c` = `1`), `dat` (`0x04095e24` = `1`), `fre` (`0x04095ecc` = `60` Hz), `lag` (`0x04095ec0` = `5` English).
- **SD Upgrade Mechanism (`0x04014dcc`):** Checks `storage/sd2/C/JL_AC5X.bfu`, validates via `upgrade_server` (`0x04034ca6`), and hands off to `uboot.boot` (`recovery_bak_data`).

---

## 8. Bricking Risk & Recovery Reality

- `uboot.boot` (`0x03f05098`) **does not implement a button-hold combo** to force USB download mode.
- `uboot.boot` enters `usb_update_mode` (`0x03f0448e`, writes `"usb_update_mode"` to `0x00f00000` and resets) **only** if:
  1. Both `sys_cfg` copies in `cmd_zone` fail CRC (`0x03f051e8`), or
  2. `sdram.apu` fails CRC or LZ4 decompression (`0x03f086ce`).
- Therefore, if a flashed `sdram.apu` decompresses cleanly and passes CRC, `uboot.boot` jumps to `0x04000000`. If custom code crashes before USB Mass Storage starts, recovery requires either:
  - A **CH341A SPI programmer + SOIC-8 test clip (~$5)** attached to the Puya P25Q16H chip, or
  - A JieLi USB download key (D+/D- resistor sequence at power-on).
- Keeping `res.res`, `audlogo.res`, and `sdram.apu` strictly within their original slots with exact stock CRCs ensures a failed or aborted flash write can never corrupt `uboot.boot` or the partition table.

---

## 9. Key Lessons & Pitfalls for Future Modders & Agents

A quick checklist of non-obvious firmware traps discovered during hardware testing—worth reading before writing new patches or resource tools:

1. **Always prefer resource-only edits (`res.res` / `audlogo.res`) over `sdram.apu` edits when possible:** `jl_flash_res.py` is locked to `0x08f000..0x147000` and cannot brick USB Mass Storage recovery even if a resource file is malformed (the UI loader simply rejects the bad page and boots straight to recording/USB).
2. **`ani.sty` enforces three CRC16-XMODEM values per page (`0x0400d336`):** Never edit `ani.sty` timing or frame lists without recomputing `page_crc16` (`+0x0e`), `reloc_crc16` (`+0x10`), and `entry_crc16` (`+0x12`), plus `hdr[0x0c]` (`total_pages_size`) when page length changes. Missing `page_crc16` silently drops Page 0 (black/skipped boot screen + no `poweron.adp`) while Page 1 (shutdown) still works.
3. **Use native `ani.sty` + `ani.pic` (`RU21`) for boot video, not `boot.mov`:** `UI_CTRL_ANIMATION` (`0x040663c2`) natively steps through a multi-frame JPEG list with 0-byte static frame reuse and synchronized `poweron.adp` audio. By contrast, `boot.mov` leaves `fb1`'s boot-time display window at `0×0` (black screen without a risky pre-USB `sdram.apu` patch).
4. **Keep `ani.pic` JPEGs strictly baseline 4:2:0 JFIF:** Every frame must be `432×240`, `SOF0` (`FFC0`, non-progressive), `yuvj420p` (`2x2, 1x1, 1x1`), default Annex K Huffman tables (`FFC4`), stripped of `COM`/`APP1..15` markers, with `fmt_id = 0x5c00 | (j + 1)` and valid `hdr_crc` + `data_crc`.
5. **Match `poweron.adp` / `poweroff.adp` sample rate to `sdram.apu` AND scale the PCM buffer:** Raising `0x040138a6` from `8000` to `32000` Hz requires **both** re-encoding `poweron.adp`/`poweroff.adp` at `32000` Hz and raising the ring buffer at `0x0401389c` from `8192 B` to `32768 B` (otherwise 32 kHz playback underruns during boot). `olight.adp` uses a separate fixed 8 kHz player (`0x040101c6`).
6. **Account for the 300 ms boot audio delay:** `boot_onchange` starts `poweron.adp` 300 ms after Page 0 displays (`sys_timeout_add(..., 300)`), and `ON_CHANGE_RELEASE` cuts audio immediately when Page 0 ends. Trim 300 ms of leading silence (or prepend 300 ms of frame-0 holds) for tight A/V sync.
7. **Stock `audlogo.res` has 0 B slack:** Always shrink the 10 never-played `.adp` clips (`--shrink-unused`, frees ~175 KB) and force the outer `respack` back to exact stock size (`252,121 B`) and stock CRC16 (`0x126e`) via `jl_sounds.force_crc16_tail` so Sector 0's SYDFS directory never needs to be touched.
8. **Test `sdram.apu` code changes in volatile RAM first:** Use `tools/jl_ram_patch.py` or `tools/jl_cmod.py` (`--mod` at `0x05FF0000`) before touching flash. Watch out for `usb0_stop`'s `USB0_OTG_STATE = 0x12` 3-second disconnect timer (§5.C) and remember key events cannot be posted synchronously inside key dispatch (`b[0x040c4bd6] & 6` — arm a short `sys_timeout_add` instead).
9. **Flash order when updating both `sdram.apu` and `res.res`/`audlogo.res`:** Both flashers enforce that every byte outside their address window matches live flash. Always build the second image with `--base-flash` pointing to the first image, and flash in that exact order (`jl_flash_res.py` → `jl_flash_sdram.py`, or vice versa).
