# SUVCON J06 Dashcam — Reverse Engineering & Custom Firmware Toolkit

This repository contains open-source reverse-engineering documentation, Python tooling, and C firmware patches for the **SUVCON J06 3-channel dashcam** (JieLi **AC57xx / DV17** SoC, stock firmware `N3J6-20240904`).

Whether you just want a **simple, clean firmware upgrade for better video & audio quality** or you want to **reverse-engineer and hack a JieLi DV17 dashcam** (custom UI, LCD color calibration, live screen streaming, boot animations, or C mods), everything in this repository is verified live on hardware over USB—with volatile RAM testing and zero-touch bootloader/partition-table flashing.

---

## Hardware & Compatibility

| Component | Details |
|---|---|
| **Model** | SUVCON **J06** 3-Channel Dashcam (see [Original User Manual](docs/ORIGINAL_MANUAL.md)) |
| **SoC** | JieLi **AC57xx** (DV17 family, dual-core `pi32v2` ISA, 32 MiB SDRAM) |
| **SPI NOR Flash** | Puya **P25Q16H** (JEDEC `0x856015`, 2 MiB, 4 KiB sectors) |
| **Front Camera (MIPI)** | SmartSens **SC2336m** (`1920×1080`, stock 25 fps → patched to native **30 fps**) |
| **Cabin Camera (DVP)** | GalaxyCore **GC0308** (VGA native, upscaled to `1280×720`) |
| **Rear Camera (TRRS)** | USB UVC rear camera (`uvc0,0`, `video3`) |
| **Display** | 2.45" LCD (`432×240` framebuffer: `fb0` 8-bit indexed OSD + `fb1` YUV420 live video) |
| **USB Modes** | Mass Storage (`1224:2725`, `DV17 DEVICE V1.00`, `UBOOT2.00` vendor SCSI) & PC Camera (`1224:2825`, UVC 1.00 MJPEG) |
| **Target Stock Firmware** | `N3J6-20240904` (app built Sep 3 2024; `uboot` 2.2.4 built Mar 17 2022) |

> **Compatibility Warning:** Static patch offsets are verified against firmware **`N3J6-20240904`**. Always back up your own flash dump first. All patchers verify expected stock bytes at every offset and will **refuse to build or flash** if your camera runs a different firmware build.

---

## Basic Firmware Upgrade (Camera Quality Only)

If you want **better recording quality while keeping the stock look, menus, fonts, watermark, boot logo, and sounds**, use the **`--preset basic`** upgrade. It modifies **only `sdram.apu`** (`0x015000..0x08f000`) directly on top of your stock flash dump—no `res.res` or `audlogo.res` flashing required.

### What Changes
- **Front 1080p bitrate:** `10,000` → **`14,000` kbps** (sharper road detail & license plates)
- **Front 1080p frame rate:** `25` → native **`30 fps`** on the `SC2336m` sensor
- **Cabin 720p bitrate:** `8,000` → **`4,500` kbps** (saves ~45% SD card space on the upscaled VGA cabin sensor)
- **Recording audio:** `8,000` Hz (telephone quality) → **`32,000` Hz** across all 3 channels and file rollovers
- **PC Camera (UVC webcam):** `1280×720 @ 25 fps` → **`1920×1080 @ 30 fps`** MJPEG
- **Charger-off shutdown delay:** `5 s` → **`15 s`** (survives brief power dips / ignition cranking)
- **USB recording guard:** prevents delayed auto-record timers from firing while in USB mode

### What Stays 100% Stock
- Stock menus, fonts, icons, and video watermark
- Stock boot/shutdown logos and 8 kHz startup/shutdown chimes
- Stock USB 3-choice connect menu (`Mass Storage` / `PC Camera` / `REC_mode`)
- Bootloader (`uboot.boot`), SYDFS partition table (Sector 0), `ver.bin`, `cmd_zone`, and `VM` settings are **never touched**

### Prerequisites
- Linux host with **Python 3.10+**, **`liblz4`** (`liblz4.so.1`), and `sudo` access for USB SCSI (`SG_IO`).

### Step-by-Step Instructions

#### 1. Back Up Your Stock SPI Flash (Read-Only)
Plug the camera into your Linux PC over USB, select **Mass Storage** on the camera screen, and take a 2-pass SHA-256 verified backup:

```bash
sudo python3 -I tools/jl_flash_backup.py --out-dir dumps --passes 2
```

Keep the resulting `dumps/flash_<timestamp>_856015.bin` file safe—it is your exact factory recovery image.

#### 2. Unpack Your Backup
```bash
python3 -I tools/jl_unpack.py dumps/flash_<timestamp>_856015.bin work/unpacked
```

#### 3. (Optional) Test Live in Volatile RAM First
Because the application runs out of SDRAM (`0x04000000`), you can test the quality patches in RAM with **zero flash writes** (a power cycle restores 100% stock firmware):

```bash
# Offline safety self-test
python3 -I tools/jl_ram_patch.py --self-test

# Apply quality patches live in volatile RAM
sudo python3 -I tools/jl_ram_patch.py --apply \
  --front-kbps 14000 --rear-kbps 4500 --audio-hz 32000 \
  --unplug-ms 15000 --front-30fps --uvc-1080p --guard-usb-rec
```

#### 4. Build & Flash the Basic Quality Image
Build a 2 MiB image that matches the exact stock `sdram.apu` size and CRC16-XMODEM (`0xf089`) so Sector 0 and `uboot.boot` stay untouched:

```bash
python3 -I tools/jl_sdram_patch.py \
  --preset basic \
  --base-flash dumps/flash_<timestamp>_856015.bin \
  --out work/flash_quality_upgrade.bin
```

*(You can override any parameter on top of `--preset basic`, e.g., `--front-kbps 16000` or `--osd-yuv 0x00eb8080` for a white watermark.)*

Dry-run first (verifies every sector outside `sdram.apu` matches live flash), then pass `--write` to program ONLY `sdram.apu` (`0x015000..0x08f000`) with full SHA-256 read-back verification:

```bash
sudo python3 -I tools/jl_flash_sdram.py --image work/flash_quality_upgrade.bin
sudo python3 -I tools/jl_flash_sdram.py --image work/flash_quality_upgrade.bin --write
```

Power-cycle the camera and you're done! To revert to 100% stock at any time, pass your original backup to `jl_flash_sdram.py --write`.

---

## Going Further: Hacking & Customization

Beyond the basic quality upgrade, this toolkit supports deep customization of every layer of the camera. See [docs/CUSTOMIZING.md](docs/CUSTOMIZING.md) for modular step-by-step guides:

- **Zero-Risk SD Card Tweaks (`tools/sd_tools.py`):** Enable hidden runtime debug logging (`LOG/SD_PRINTF.BIN`) and set the RTC clock or any of the 42 `db_cfg` settings via `config.bin`.
- **Custom Video Watermark (`tools/jl_osd_font.py`):** Change watermark text, YUV color, and the hardware 2bpp ASCII font (prebuilt CC0 fonts included in [assets/](assets/)).
- **LCD Color Calibration (`tools/jl_screen_color.py`):** Fix the stock blue-shifted/washed-out LCD tint live over USB or permanently in `res.res` (`scr_scene_1..5.bin`).
- **Custom Menu Fonts, Flat UI & UX Overhaul (`tools/jl_menu_font.py`, `tools/jl_flat_ui.py`, `tools/jl_noto_fonts.py`, `tools/jl_ux_res.py`):** Re-render `str.res` / `ascii.res` / `menu.res` with custom TTF or pixel fonts and flat themes.
- **USB UX Bridge & Live PC Screen Preview (`tools/jl_screen_preview.py`):** Auto-enter Mass Storage on USB plug-in, switch freely between Mass Storage / PC Camera / Dashcam Mode without unplugging, stream the live 432×240 LCD at 15–30 fps, and inject remote button presses (`FD 55`).
- **Custom Boot Animations & 32 kHz Startup/Shutdown Sounds (`tools/jl_sounds.py`, `tools/jl_ani_video.py`):** Replace startup/shutdown audio or convert short videos into native multi-frame `432×240` `ani.sty` + `ani.pic` boot animations (`audlogo.res` only—zero brick risk).
- **Firmware Control-Flow Explorer & C Mods (`tools/jl_fwmap.py`, `tools/jl_cmod.py`, [c_patches/](c_patches/)):** Browse the disassembled 2,718-function call graph in HTML, compile standalone `pi32v2` C stubs, or load larger C mods into spare top-of-RAM (`0x05FF0000`).

### Customization Examples

A few examples of what you can build with the UI, font, and resource tools in this repo (none of these are forced by `--preset basic`):

| Before vs. After: Flat UI Theme & Custom Icons (`jl_flat_ui.py`) | Custom Noto Sans Menu Fonts & Keycap Footer Buttons (`jl_ux_res.py`) |
| :---: | :---: |
| ![Flat UI Before/After](docs/images/flat_ui_preview.png) | ![UX Overhaul Preview](docs/images/ux_overhaul_preview.png) |

| Pixel Font USB Mode Menu (`jl_menu_font.py`) | Pixel Font Settings Menu (`jl_menu_font.py`) |
| :---: | :---: |
| ![Pixel USB Mode Menu](docs/images/mode_menu.png) | ![Pixel Settings Menu](docs/images/settings_menu.png) |

**2bpp Video Watermark Font & Color Comparison (`jl_osd_font.py`):**

![2bpp Video OSD Font Preview](docs/images/osd_font_preview.png)

---

## Safety & Recovery

- **Hard address locks:** `jl_flash_sdram.py` can only erase/write `0x015000..0x08f000`; `jl_flash_res.py` can only erase/write `0x08f000..0x147000`. Neither tool can touch Sector 0 (SYDFS directory), `uboot.boot`, `ver.bin`, `cmd_zone`, or `VM`.
- **Dry-run by default:** Both flashers read back live flash first, verify every byte outside the target window matches, save automatic sector backups before erasing, and refuse to write unless `--write` is explicitly passed.
- **Bricking caveat:** `uboot.boot` has no button-hold recovery combo. If a bad `sdram.apu` passes LZ4+CRC and then crashes before USB Mass Storage starts, recovery requires an inexpensive **CH341A SPI programmer + SOIC-8 test clip (~$5)** on the P25Q16H chip (or a JieLi USB download key). Always test experimental code changes in volatile RAM via `jl_ram_patch.py` first.

---

## Documentation & Repository Layout

| Path | Description |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Hardware & firmware reverse-engineering reference (flash map, `uboot` LZ4/CRC checks, GF(2) CRC solver, `UBOOT2.00` + `FD 55` protocol, patch & code-cave map, OTG `0x12` fix, resource formats) |
| [docs/CUSTOMIZING.md](docs/CUSTOMIZING.md) | Modular customization cookbook (SD tools, quality tuning, OSD & menu fonts, LCD color calibration, boot animations/sounds, live preview, C stubs & C mods) |
| [docs/FIRMWARE_MAP.md](docs/FIRMWARE_MAP.md) | Control-flow map of `sdram.apu` (apps, boot sequence, event & UI flow, interactive call-graph explorer) |
| [docs/ORIGINAL_MANUAL.md](docs/ORIGINAL_MANUAL.md) | Scanned, arranged, and transcribed original **SUVCON J06** user manual + full 18-page PDF ([docs/manual/SUVCON_J06_Manual.pdf](docs/manual/SUVCON_J06_Manual.pdf)) |
| [c_patches/](c_patches/) | Reproducible `pi32v2` C stubs (`stub1`–`stub8`), firmware headers (`dv17_fw.h`, `dv17_mod.h`, `dv17_api.h`), linker symbols (`dv17_syms.ld`), example C mods (`mods/`), and `Makefile` (`make verify`) |
| [assets/](assets/) | Prebuilt 9,088-byte 2bpp video watermark fonts (`osd_kenney_mini_square_mono.bin`, `osd_noto_sans_medium.bin`) |
| `tools/jl_flash_backup.py` | Read-only USB SPI NOR flash dumper (multi-pass SHA-256 verified) |
| `tools/jl_unpack.py` / `tools/jl_repack.py` | Full SYDFS / `BANKCB` / `sdram.apu` / `res.res` / `audlogo.res` unpacker, repacker, and verifier |
| `tools/jl_ram_probe.py` / `tools/jl_ram_patch.py` | Read-only SDRAM inspector and volatile RAM-only live patcher (zero flash writes) |
| `tools/jl_sdram_patch.py` / `tools/jl_flash_sdram.py` | Static `sdram.apu` builder (`--preset basic` or `--preset full`, exact size + GF(2) CRC16) and window-locked flasher |
| `tools/jl_res_patch.py` / `tools/jl_flash_res.py` | `res.res` CRC-preserving splicer and window-locked flasher (`res.res` + `audlogo.res`) |
| `tools/jl_osd_font.py` / `tools/jl_menu_font.py` | 2bpp video watermark font builder and `str.res` (`RU21` RLE) menu font re-renderer |
| `tools/jl_screen_color.py` / `tools/jl_flat_ui.py` / `tools/jl_noto_fonts.py` / `tools/jl_menu_res.py` / `tools/jl_ux_res.py` | LCD color calibration (`scr_scene_*.bin`), QuickLZ `menu.res` bitmap editor, flat UI theme, Noto font pack, and UX resource overhaul |
| `tools/jl_sounds.py` / `tools/jl_ani_video.py` / `tools/jl_boot_anim.py` | IMA-ADPCM startup/shutdown sound encoder, native multi-frame JPEG boot video builder (`audlogo.res`), and experimental `boot.mov` tool |
| `tools/jl_screen_preview.py` | Live 432×240 LCD web previewer (`fb0`/`fb1`) + `FD 55` remote button controller |
| `tools/sd_tools.py` | Zero-risk SD card helper (`LOG/SD_PRINTF.BIN` debug logger + `config.bin` RTC/settings writer) |
| `tools/jl_fwmap.py` / `tools/jl_cmod.py` | Disassembly call-graph explorer builder and top-of-RAM C mod compiler |
| `tools/pi32v2.py` / `tools/jl_xref.py` / `tools/jl_fwparse.py` / `tools/movwalk.py` | Offline `pi32v2` disassembler, string/function cross-referencer, SYDFS parser, and MOV atom walker |

*(Local directories `dumps/`, `work/`, `toolchain/`, and `third_party/` are `.gitignore`d to keep vendor firmware dumps, scratch builds, and external toolchains out of version control.)*

---

## Acknowledgements

- JieLi SYDFS, `ENC` LFSR, `UBOOT2.00` SCSI protocol, `pi32v2` ISA, and Ghidra support from [`kagaimiq/jielie`](https://github.com/kagaimiq/jielie), [`kagaimiq/jl-uboot-tool`](https://github.com/kagaimiq/jl-uboot-tool), and [`kagaimiq/ghidra-jieli`](https://github.com/kagaimiq/ghidra-jieli).
- Fonts: [Kenney Fonts](https://kenney.nl/assets/kenney-fonts) (CC0), [Noto Sans](https://fonts.google.com/noto) (OFL), and [raylib](https://www.raylib.com/) default pixel font.

---

## License

All original code, patches, and documentation in this repository are released into the public domain under **CC0 1.0 Universal** — see [LICENSE](LICENSE). Third-party assets (such as the Noto Sans font under OFL and the archived original user manual for reference) remain subject to their respective licenses.
