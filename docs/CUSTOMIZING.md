# Customization Cookbook

Practical, modular guide to customizing the **SUVCON J06 (JieLi DV17 / AC57xx)** dashcam—starting from zero-risk SD card tweaks and the basic camera quality upgrade, all the way to LCD color calibration, custom UI themes, boot animations, and compiling custom C patches with the JieLi `pi32v2` toolchain.

---

## Prerequisites

- **Linux host** with Python 3.10+ (all core USB/flash/preview tools use the Python standard library only).
- **`liblz4`** (`liblz4.so.1`) for `tools/jl_sdram_patch.py` (`sdram.apu` LZ4-HC compression + verification).
- **Root / `sudo` access** for USB `SG_IO` SCSI communication with the dashcam block device (`/dev/sdX`).
- **Optional (media & fonts):**
  - `ffmpeg` / `ffprobe` for custom boot/shutdown sounds (`jl_sounds.py`) and animated boot videos (`jl_ani_video.py`).
  - ImageMagick (`convert`) + Pillow (`PIL`) for rendering custom `.ttf` menu or OSD fonts (`jl_menu_font.py`, `jl_osd_font.py`, `jl_noto_fonts.py`).
- **Optional (for editing C stubs / C mods):** JieLi Linux `pi32v2` LLVM toolchain placed under `toolchain/jieli-linux-toolchains-20260730.1/pi32v2/bin` (or passed via `TC=...` to `make`).

---

## 1. Zero-Risk SD Card Tweaks (No Flashing)

Use [tools/sd_tools.py](../tools/sd_tools.py) with the camera's microSD card mounted:

```bash
# Set RTC clock (30s ahead to account for eject/boot), disable button beeps (kvo=0), and enable debug logging
python3 tools/sd_tools.py setup --mount /run/media/$USER/SDCARD --time-offset 30 --set kvo=0

# After booting the camera once so it applies config.bin, remove config.bin
# (otherwise the firmware re-applies the timestamp on every boot!)
python3 tools/sd_tools.py clean-config --mount /run/media/$USER/SDCARD

# Inspect generated firmware logs (LOG/LOG****.TXT) and newest recordings
python3 tools/sd_tools.py inspect --mount /run/media/$USER/SDCARD
```

Any of the 42 `db_cfg` keys can be passed via `--set key=value` (e.g., `kvo=0`, `cyc=3`, `pro=60`, `wdr=1`, `dat=1`, `fre=60`, `lag=5`).

---

## 2. Basic Quality Upgrade & Video/Audio Tuning (`sdram.apu`)

### A. Live Test First in Volatile RAM

With the camera connected in **Mass Storage** mode (or with the UX bridge active), test your settings in volatile RAM with zero flash risk (a power cycle restores stock firmware):

```bash
# Basic quality upgrade (keeps stock OSD, stock USB menu, stock sounds)
sudo python3 -I tools/jl_ram_patch.py --apply \
  --front-kbps 14000 \
  --rear-kbps 4500 \
  --audio-hz 32000 \
  --unplug-ms 15000 \
  --front-30fps \
  --uvc-1080p \
  --guard-usb-rec
```

Optional extras you can add to the command above:
- `--osd-yuv 0x00eb8080`: change watermark color (`0x00e20095` stock yellow, `0x00eb8080` pure white, `0x00d21092` red, `0x00aac210` cyan).
- `--osd-text "yyyy-nn-dd hh:mm:ss"`: custom watermark template (up to 31 ASCII chars; `yyyy`, `nn` month, `dd`, `hh`, `mm`, `ss` are filled dynamically).
- `--osd-font assets/osd_kenney_mini_square_mono.bin`: swap the 2bpp ASCII watermark font.
- `--ux-bridge`: keep the vendor SCSI bridge alive in Dashcam Mode for live LCD streaming and seamless USB mode switching.

Useful parameter ranges:
- `--front-kbps`: `2000..24000` (stock `10000`; `14000`–`16000` gives noticeably sharper license plates).
- `--rear-kbps`: `2000..16000` (stock `8000`; `4500` saves ~45% space on the upscaled VGA cabin camera).
- `--audio-hz`: `8000`, `11025`, `12000`, `16000`, `22050`, `24000`, `32000` (stock `8000`).
- `--unplug-ms`: `3000..30000` (stock `5000` = 5 s delay after car power cuts).

Check or revert volatile RAM patches at any time:

```bash
sudo python3 -I tools/jl_ram_patch.py --status
sudo python3 -I tools/jl_ram_patch.py --revert
```

### B. Bake Permanently into `sdram.apu`

**Option 1 — Basic Quality Upgrade (recommended starting point):**
Works directly on top of your stock flash dump—no `res.res` or `audlogo.res` changes needed:

```bash
python3 -I tools/jl_sdram_patch.py \
  --preset basic \
  --base-flash dumps/flash_<timestamp>_856015.bin \
  --unpacked-dir work/unpacked \
  --out work/flash_quality_upgrade.bin
```

**Option 2 — Full Custom Firmware (adds white OSD + Kenney font + UX bridge + 32 kHz chime player):**
*(Note: `--sound-hz 32000` requires re-encoding `poweron.adp` and `poweroff.adp` at 32 kHz via §6 below, or pass `--sound-hz 8000` to keep stock chimes.)*

```bash
python3 -I tools/jl_sdram_patch.py \
  --preset full \
  --base-flash work/mod/final/flash.bin \
  --unpacked-dir work/unpacked \
  --front-kbps 14000 \
  --rear-kbps 4500 \
  --audio-hz 32000 \
  --unplug-ms 15000 \
  --osd-yuv 0x00eb8080 \
  --osd-text "yyyy-nn-dd hh:mm:ss" \
  --osd-font assets/osd_kenney_mini_square_mono.bin \
  --sound-hz 8000 \
  --out work/mod/final/flash_custom.bin
```

`--base-flash` must always match what is currently on your camera's SPI flash (either your stock dump from `dumps/`, or your latest flashed image if you already modified `res.res` / `audlogo.res`).

Flash strictly `sdram.apu` (`0x015000..0x08f000`):

```bash
# Dry run (verifies every sector outside sdram.apu matches live flash)
sudo python3 -I tools/jl_flash_sdram.py --image work/flash_quality_upgrade.bin

# Program changed 4 KiB sectors + full SHA-256 read-back verify
sudo python3 -I tools/jl_flash_sdram.py --image work/flash_quality_upgrade.bin --write
```

---

## 3. Custom 2bpp Video OSD Watermark Font

Two prebuilt 9,088-byte hardware 2bpp fonts are included in [assets/](../assets/):
- [assets/osd_kenney_mini_square_mono.bin](../assets/osd_kenney_mini_square_mono.bin) (Kenney Mini Square Mono, CC0)
- [assets/osd_noto_sans_medium.bin](../assets/osd_noto_sans_medium.bin) (Noto Sans Medium, OFL)

![2bpp Video OSD Font Comparison](images/osd_font_preview.png)

To generate your own 9,088-byte 2bpp font from any `.ttf`:

```bash
python3 tools/jl_osd_font.py \
  --ttf "/path/to/YourFont.ttf" \
  --pointsize 24 \
  --outline 1 \
  --out work/osd_custom.bin \
  --preview work/osd_custom_preview.png \
  --sample "2026-12-13 12:34:56"
```

Inspect `work/osd_custom_preview.png`, tune `--pointsize`, `--y-offset`, `--outline`, or `--bold`, and pass `--osd-font work/osd_custom.bin` to `jl_ram_patch.py` or `jl_sdram_patch.py`.

---

## 4. LCD Color Calibration (`res.res` / `scr_scene_*.bin`)

The stock `scr_scene_1..5.bin` profiles boost blue/green gains and clip highlights, giving the LCD a cool/washed-out tint. [tools/jl_screen_color.py](../tools/jl_screen_color.py) lets you inspect, live-tune over USB, and bake neutral LCD calibration into `res.res` (zero brick risk):

```bash
# Live RAM preview over USB (power cycle restores flash)
sudo python3 tools/jl_screen_color.py --live --preset neutral

# Interactive web tuner
sudo python3 tools/jl_screen_color.py --web --port 8766

# Bake into res.res and flash ONLY res.res
python3 tools/jl_screen_color.py --preset neutral \
  --base-flash work/mod/final/flash.bin \
  --out-flash  work/mod/final/flash_neutral_scr.bin
sudo python3 -I tools/jl_flash_res.py --image work/mod/final/flash_neutral_scr.bin
sudo python3 -I tools/jl_flash_res.py --image work/mod/final/flash_neutral_scr.bin --write
```

---

## 5. Custom Menu Fonts, Flat UI & Wording (`res.res`)

All UI graphics and menu strings live in `res.res` (`0x08f000..0x109000`), which can be flashed safely via `tools/jl_flash_res.py`.

### A. Re-render English Menu Strings (`str.res`)

1. **Edit English strings** (optional): open [tools/en_strings.py](../tools/en_strings.py) (records `430..644`). For example, record `531` controls the third USB mode menu item (`"Dashcam Mode"`, stock `"REC_mode"`).
2. **Re-render `str.res`**:
   - For pixel TTFs, pick grid-exact point sizes (e.g., Kenney Pixel: multiples of 16 → `--size 32 --small-size 16`).
   - Add `--mode-menu-raylib` to keep the crisp raylib default font on the 3-item USB mode menu while using your TTF for settings screens.

   ```bash
   python3 tools/jl_menu_font.py \
     --in  work/unpacked/res_res/str.res \
     --out work/mod/final/str.res \
     --ttf "/path/to/Kenney Pixel.ttf" --size 32 --small-size 16 \
     --mode-menu-raylib \
     --sheet work/mod/final/str_en_preview.png
   ```

3. **Splice into a 2 MiB flash image and flash strictly `res.res`**:

   ```bash
   python3 -I tools/jl_res_patch.py \
     --base-flash dumps/flash_<timestamp>_856015.bin \
     --replace str.res=work/mod/final/str.res \
     --out work/mod/final/flash_menu_font.bin

   sudo python3 -I tools/jl_flash_res.py --image work/mod/final/flash_menu_font.bin
   sudo python3 -I tools/jl_flash_res.py --image work/mod/final/flash_menu_font.bin --write
   ```

### B. Flat UI Theme & Noto Font Pack (`menu.res` / `ly.sty` / `ascii.res`)

Additional UI tools in `tools/` let you restyle `menu.res` bitmaps and `ly.sty` palettes:
- [tools/jl_menu_res.py](../tools/jl_menu_res.py): inspect, export, and replace QuickLZ-compressed 8-bit indexed bitmaps in `menu.res`.
- [tools/jl_flat_ui.py](../tools/jl_flat_ui.py): replace stock beveled/gradient bars, borders, and icons with a flat dark theme (customizable via `--bg`, `--bar`, `--accent`, `--border`, etc.).
- [tools/jl_noto_fonts.py](../tools/jl_noto_fonts.py): render `str.res`, `ascii.res`, and `menu.res` text assets with Noto Sans.
- [tools/jl_ux_res.py](../tools/jl_ux_res.py): apply keycap footer labels and optional `uxmod.bin` C-mod packaging.

| Flat UI Before/After (`jl_flat_ui.py`) | Noto Sans + Keycap Buttons (`jl_ux_res.py`) |
| :---: | :---: |
| ![Flat UI Before/After](images/flat_ui_preview.png) | ![UX Overhaul Preview](images/ux_overhaul_preview.png) |

---

## 6. Custom Boot/Shutdown Logos, Sounds & Animated Boot Videos (`audlogo.res`)

After unpacking (`work/unpacked/audlogo_res/`):
- **Boot & shutdown logos:** `ani.pic` is an `RU21` container holding Page 0 (boot logo / multi-frame animation, stock 1 JPEG @ `0x458`) and Page 1 (shutdown logo @ `0x7145`).
- **Sound effects:** 13 headerless low-nibble-first 4-bit IMA-ADPCM `.adp` clips. Only `poweron.adp`, `poweroff.adp`, and `olight.adp` are ever played by the firmware; the other 10 (`~175 KB`) can be replaced with 64 B of silence (`--shrink-unused`) to free space.
- **Timing:** `boot_onchange` starts `poweron.adp` 300 ms after the boot screen appears; `off_onchange` starts `poweroff.adp` immediately. Each screen's release event stops its sound. Stock `ani.sty` durations are `4000 ms` (boot) and `2000 ms` (power-off).

### A. Replacing Startup / Shutdown Audio (`tools/jl_sounds.py`)

`jl_sounds.py` converts any audio file with `ffmpeg`, encodes IMA-ADPCM, updates `ani.sty` timers and all three per-page CRC16s, and repacks `audlogo.res` at exact stock size (`252,121 B`) and stock CRC16 (`0x126e`):

```bash
# On stock 8 kHz firmware (or --preset basic):
python3 tools/jl_sounds.py \
  --base-flash work/flash_quality_upgrade.bin \
  --rate 8000 --shrink-unused \
  --set poweron.adp=/path/to/startup.wav \
  --boot-screen-ms 4000 \
  --out-flash work/flash_sounds.bin

sudo python3 -I tools/jl_flash_res.py --image work/flash_sounds.bin
sudo python3 -I tools/jl_flash_res.py --image work/flash_sounds.bin --write
```

**Upgrading chimes to 32 kHz:** At 8 kHz, DAC aliasing makes high notes sound harsh. Raising `--sound-hz 32000` in `jl_sdram_patch.py` upgrades both the DAC sample rate (`0x040138a6`) and PCM ring buffer (`0x0401389c`, `8192 → 32768 B`). **Both `poweron.adp` and `poweroff.adp` must be encoded at 32 kHz** (`jl_sounds.py --rate 32000`) to match. Flash order: `audlogo.res` first (`jl_flash_res.py`), then `sdram.apu` (`jl_flash_sdram.py`).

### B. Animated Boot Video + Synchronized Sound (`tools/jl_ani_video.py`)

[tools/jl_ani_video.py](../tools/jl_ani_video.py) converts any short video clip (`.mp4`, `.mov`, `.gif`, etc.) directly into a native multi-frame `432×240` `ani.sty` + `ani.pic` (`RU21`) JPEG animation plus synchronized `poweron.adp` audio—modifying **only `audlogo.res`** (`0x109000..0x147000`, zero brick risk, shutdown logo and `poweroff.adp` preserved):

```bash
# Encode a short video (~3-4 s) at ~12 fps with auto JPEG quality & synced audio
# Use --audio-rate 8000 for stock / --preset basic firmware, or --audio-rate 32000 for --sound-hz 32000 firmware
python3 tools/jl_ani_video.py \
  --video /path/to/startup.mp4 \
  --base-flash work/flash_quality_upgrade.bin \
  --out-flash work/flash_boot_ani.bin \
  --audio-rate 8000 \
  --period-ms 83 \
  --preview-gif work/boot_preview.gif

# Dry-run first, then flash ONLY audlogo.res
sudo python3 -I tools/jl_flash_res.py --image work/flash_boot_ani.bin
sudo python3 -I tools/jl_flash_res.py --image work/flash_boot_ani.bin --write
```

Tips:
- **Match `--audio-rate` to `sdram.apu`:** `8000` for stock / `--preset basic`, `32000` for `--sound-hz 32000`.
- **Automatic A/V sync:** Automatically aligns to the firmware's `300 ms` boot audio delay and normalizes loudness for the small built-in speaker.
- **Space budget:** Shrinks the 10 unused `.adp` clips, deduplicates static frames (`--dedup-mad 0.45`, reused frames cost 0 B), and binary-searches the sharpest baseline 4:2:0 JPEG quality that fits inside `252,121 B`.
- **Aspect ratio:** `--fit fill` (default) scales & center-crops edge-to-edge to `432×240`; use `--fit contain` to letterbox.

*(Experimental H.264 `boot.mov` notes are documented in [docs/ARCHITECTURE.md](ARCHITECTURE.md) §6.E and [tools/jl_boot_anim.py](../tools/jl_boot_anim.py).)*

---

## 7. USB UX Bridge, Live PC Screen Preview & Remote Buttons

When `--ux-bridge` is enabled (either in volatile RAM via `jl_ram_patch.py --ux-bridge` or permanently via `jl_sdram_patch.py --preset full`), the camera keeps its vendor SCSI bridge alive even in Dashcam Mode and lets you switch USB modes without unplugging:
- `--usb-connect msd` (default in `full`): plugging into a PC auto-selects Mass Storage after ~1 s; `--usb-connect menu` keeps the stock 3-choice menu.
- Tapping **MENU** on the Mass Storage / PC Camera screen (or holding **OK** anywhere) opens the USB mode menu.

With the UX bridge active, stream the live 432×240 LCD and send remote button presses over USB:

```bash
# Start local web UI (live 432x240 LCD stream + clickable buttons + keyboard shortcuts)
sudo python3 tools/jl_screen_preview.py --port 8765

# Capture a single PNG screenshot (OSD layer only, or add --video to blend live camera feed)
sudo python3 tools/jl_screen_preview.py --snap screen.png
sudo python3 tools/jl_screen_preview.py --snap screen_with_video.png --video

# Send a single remote button press
sudo python3 tools/jl_screen_preview.py --key MODE
sudo python3 tools/jl_screen_preview.py --key LONG_OK
sudo python3 tools/jl_screen_preview.py --key OK
```

---

## 8. Writing & Compiling Custom C Patches (`c_patches/`)

### A. Code-Cave C Stubs

The `pi32v2` C stubs live in [c_patches/](../c_patches/) and compile cleanly with the JieLi Linux `pi32v2` LLVM toolchain:
- [c_patches/dv17_fw.h](../c_patches/dv17_fw.h) — firmware function prototypes, hardware/RAM registers, and struct offsets.
- [c_patches/dv17_syms.ld](../c_patches/dv17_syms.ld) — absolute SDRAM symbol addresses from `sdram_04000000.bin`.
- `stub1_usb_close.c`, `stub2_usb_start.c`, `stub6_usb_offline.c` — UX bridge & UVC OTG `0x12` fix.
- `stub7_key_voice_guard.c` — optional button-beep mute while recording (`--mute-beep-rec`).
- `stub8_uxmod_loader.c` — optional boot-time loader for `res.res/uxmod.bin` (`--uxmod-loader`).

Build and verify byte-exact match against `tools/jl_ram_patch.py`:

```bash
make -C c_patches verify
# Or specify a custom toolchain path:
make -C c_patches verify TC=/path/to/pi32v2/bin
```

### B. Top-of-RAM C Mods (`tools/jl_cmod.py`)

When a mod is too large for the ~1 KiB `GC2053` code cave, **C mods** compile ordinary C linked at `0x05FF0000` (top 64 KiB of the 32 MiB SDRAM, far above the heap break) and wire into firmware via `MOD_HOOK_PTR` / `MOD_HOOK_CALL` declared in [c_patches/dv17_mod.h](../c_patches/dv17_mod.h) and [c_patches/dv17_api.h](../c_patches/dv17_api.h).

To find hook sites, use `tools/jl_fwmap.py` ([docs/FIRMWARE_MAP.md](FIRMWARE_MAP.md)). Example with [c_patches/mods/key_counter.c](../c_patches/mods/key_counter.c):

```bash
python3 -I tools/jl_cmod.py c_patches/mods/key_counter.c
sudo python3 -I tools/jl_ram_patch.py --mod work/cmod/key_counter/key_counter.json
sudo python3 -I tools/jl_ram_patch.py --mod-read work/cmod/key_counter/key_counter.json counts 32
sudo python3 -I tools/jl_ram_patch.py --mod-revert work/cmod/key_counter/key_counter.json
```

A power cycle removes volatile C mods cleanly.

---

## 9. Reverting Back to 100% Stock Firmware

As long as the camera still enters Mass Storage mode (or has the UX bridge running), you can restore your original stock backup cleanly:

```bash
# If you only flashed sdram.apu (e.g. --preset basic):
sudo python3 -I tools/jl_flash_sdram.py --image dumps/flash_<timestamp>_856015.bin --write

# If you also flashed res.res / audlogo.res:
# Restore each partition against an image whose other half matches live flash
# so both flashers' out-of-window byte checks pass without bypassing safety rails.
sudo python3 -I tools/jl_flash_res.py --image dumps/flash_<timestamp>_856015.bin --write
```
