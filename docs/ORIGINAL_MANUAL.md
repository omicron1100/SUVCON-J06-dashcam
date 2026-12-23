# SUVCON J06 — Original User Manual Reference

Cleaned, rotated, cropped, and transcribed reference of the original printed **SUVCON 3CH Dash Camera (Model J06)** user manual.

- **Full Arranged PDF:** [docs/manual/SUVCON_J06_Manual.pdf](manual/SUVCON_J06_Manual.pdf) (18 pages: Cover, Catalog, Pages 1–16)
- **Individual Scanned Pages:** [docs/manual/pages/](manual/pages/)

> **Hardware / Firmware Notes (Manual vs. Stock Unit in This Repo):**
> - The printed manual lists firmware version **`N3D4C-J06-20230822`** (Page 15), whereas the unit dumped in this repository runs **`N3J6-20240904`**.
> - The printed manual lists a `2.45 inch LCD Display` (actual framebuffer is `432×240`).
> - The rear camera port (labeled **5. Rear Cam Interface / AV** on Page 4) is a TRRS jack carrying a USB UVC rear camera (`uvc0,0`).
> - Typos in the original printed text (e.g. *"Camrea"*, *"swith"*, *"valle"*) have been lightly normalized for searchability while preserving the original meaning and exact menu labels.

---

## Table of Contents (Catalog)

| Section | Manual Page | Scan |
|---|---|---|
| Cover | Cover | [00a_cover.jpg](manual/pages/00a_cover.jpg) |
| Catalog | Catalog | [00b_catalog.jpg](manual/pages/00b_catalog.jpg) |
| [Warning](#warning-page-1) | 1 | [01_warning.jpg](manual/pages/01_warning.jpg) |
| [Common Problems and Solutions](#common-problems-and-solutions-pages-23) | 2–3 | [02_faq_1.jpg](manual/pages/02_faq_1.jpg), [03_faq_2.jpg](manual/pages/03_faq_2.jpg) |
| [Dash Cam Detail Introduction](#dash-cam-detail-introduction-page-4) | 4 | [04_detail_intro.jpg](manual/pages/04_detail_intro.jpg) |
| [Button Function](#button-function-page-5) | 5 | [05_button_function.jpg](manual/pages/05_button_function.jpg) |
| [Set Up and Installation](#set-up-and-installation-pages-68) | 6–8 | [06_setup_mount.jpg](manual/pages/06_setup_mount.jpg), [07_setup_rear_1.jpg](manual/pages/07_setup_rear_1.jpg), [08_setup_rear_2.jpg](manual/pages/08_setup_rear_2.jpg) |
| [Operating Modes & Screen Icons](#operating-modes--screen-icons-pages-910) | 9–10 | [09_operating_mode.jpg](manual/pages/09_operating_mode.jpg), [10_screen_icons.jpg](manual/pages/10_screen_icons.jpg) |
| [Video Recording Menu](#video-recording-menu-pages-1112) | 11–12 | [11_video_menu_1.jpg](manual/pages/11_video_menu_1.jpg), [12_video_menu_2.jpg](manual/pages/12_video_menu_2.jpg) |
| [Photo Taking Mode](#photo-taking-mode-page-13) | 13 | [13_photo_mode.jpg](manual/pages/13_photo_mode.jpg) |
| [Playback Mode](#playback-mode-page-14) | 14 | [14_playback_mode.jpg](manual/pages/14_playback_mode.jpg) |
| [System Setting Menu](#system-setting-menu-page-15) | 15 | [15_system_menu.jpg](manual/pages/15_system_menu.jpg) |
| [Specification](#specification-page-16) | 16 | [16_specification.jpg](manual/pages/16_specification.jpg) |

---

## Warning (Page 1)

- Before removing the suction cup from the dash cam, remove the suction mount from the glass and horizontally push the bottom socket that connects the suction cup to the dash cam (the instructions on Page 6 show how to push the bottom of the socket). If not used correctly, it will damage the base. Do not remove the suction cup from the dash cam socket while it is still secured to the glass, as this will easily damage the suction cup.
- This product is intended for use in motor vehicles only. Do NOT install the camera where it might block the driver's view of the road (including the mirrors) or the deployment of an airbag.
- Before using this device, insert the memory card first, format the microSD card to **FAT32** on a PC first, then format the memory card in the camera menu.
- This camera records video at high resolution. Use a high-speed Micro SD card (**Class 10 or above**). A 16 GB or 128 GB Micro SD card is recommended; compatible with up to **128 GB** SD cards.
- For safety reasons, this camera has a small built-in battery, which is used to save the video file after the external power supply cuts off (when the car turns off).
- Be sure the camera lens is clean and nothing is blocking the lens.
- Do NOT leave the camera in direct sunlight for a long period of time or where the temperature could go above **140°F (60°C)**.
- Any silicone suction mount will shrink when exposed to heat, so do not install the suction mount at more than **140°F / 60°C** to avoid the suction mount falling.
- Before installing the adjustable suction mount, peel off the protective film on the suction mount and clean the dust off the glass to prevent dust and air from entering between the mount and glass.

---

## Common Problems and Solutions (Pages 2–3)

**After-sales support email:** `support@suvcon.store`

**Q: Dash cam prompts you to format / format again a few days later?**
**A:** Format once according to the prompt, and check whether **Loop Recording** is enabled. If loop recording is off, the camera will not automatically overwrite previous videos and the SD card memory will soon be full.

**Q: Why doesn't pressing the "Menu" button respond when recording?**
**A:** When recording, you must pause recording before entering the menu page: press the **OK** button to pause, then press the **Menu** button.

**Q: Even though the screen saver is set, the screen turns on/off randomly.**
**A:** The power supply may not be stable; try another car charger.

**Q: Why does the dash cam drain the car battery?**
**A:** Check whether the car's cigarette lighter port stays powered after you turn off the car engine.

**Q: The camera keeps starting and turning off?**
**A:** That could be the **Parking Monitor** function being triggered; check the setup menu.

**Q: The dash cam stops automatically while recording.**
**A:**
1. Check whether the memory card is full.
2. Check whether the Micro SD card is high-speed (Class 10 or above).
3. Check the memory card—there may be too many locked videos preventing loop recording from working properly.
4. Check the car charger connection; if the connection is loose and power is unstable, the camera will automatically turn off.

**Q: Video played on the computer is not smooth or is jammed.**
**A:**
1. Try playing the video with another player, such as **PotPlayer** or **VLC**.
2. Format your Micro SD card in the camera.
3. Run a speed test on the memory card to ensure write speed is **over 10 MB/s**.

**Q: There is stripe interference (flicker) in the image.**
**A:** Wrong light frequency setting. Set **Frequency** to **50Hz** or **60Hz** according to local mains frequency.

**Q: Why does the rear camera record a black screen for a while and not work?**
**A:** Check whether each port is properly connected. If the power/AV cable is not properly seated, the rear camera may not be powered.

---

## Dash Cam Detail Introduction (Page 4)

![Dash cam detail introduction](manual/pages/04_detail_intro.jpg)

| # | Component | Notes |
|---:|---|---|
| **1** | **Front Lens** | Main front-facing 1080p lens |
| **2** | **Screen** | 2.45" LCD display (`432×240`) |
| **3** | **Inside** | Cabin-facing camera lens (with 4 IR LEDs) |
| **4** | **Type-C Power In** | USB Type-C port (5V / 1.5A power + USB data) |
| **5** | **Rear Cam Interface** | AV / TRRS jack for rear camera |
| **6** | **Mount Socket** | Slide-in suction mount rail |
| **7** | **MIC** | Built-in microphone pinhole |
| **8** | **Power** | Power / screen backlight button |
| **9** | **OK** | Confirm / Start-Stop recording / Capture button |
| **10** | **UP** | Navigate up / Switch camera view |
| **11** | **Menu** | Settings menu / Long-press Mode switch |
| **12** | **Down** | Navigate down / Toggle audio recording |
| **13** | **Memory Card Slot** | Micro SD (TF) card slot (up to 128 GB) |
| **14** | **Reset** | Recessed hardware reset pinhole |

---

## Button Function (Page 5)

| Button | Behavior |
|---|---|
| **Power** | • **Long press:** Turn ON / OFF the camera.<br>• **Short press:** Darken / brighten (toggle) the screen. |
| **OK** | • **Standby / Video / Photo Mode (short press):** Start/stop video recording or take a photo.<br>• **Setting Menu (short press):** Confirm selection and adjustment.<br>• **Playback (short press):** Select and play recorded files. |
| **UP** | • **Setting Menu (short press):** Select option and adjust values.<br>• **Playback:** Short press to select media files; long press to switch between front and rear media files.<br>• **During video recording (short press):** Switch front, rear, and inside camera display layout. |
| **Menu / Mode** | • Press **OK** to pause recording first.<br>• **Short press once:** Access the current mode's settings menu.<br>• **Short press a second time:** Access the **System Setting Menu**.<br>• **Standby (long press):** Switch mode between **Video / Photo / Playback**. |
| **Down** | • **Setting Menu (short press):** Select option and adjust values.<br>• **Playback:** Short press to select media files; long press to switch between front and rear media files.<br>• **During video recording (short press):** Turn ON / OFF audio recording. |

---

## Set Up and Installation (Pages 6–8)

| Mount & Cable Routing (Page 6) | Rear Camera Pos. 1 (Page 7) | Rear Camera Pos. 2 & Wiring (Page 8) |
| :---: | :---: | :---: |
| ![Page 6](manual/pages/06_setup_mount.jpg) | ![Page 7](manual/pages/07_setup_rear_1.jpg) | ![Page 8](manual/pages/08_setup_rear_2.jpg) |

### Suction Cup Mount (Page 6)
- **Lock / Unlock on glass:** Twist the regulator behind the suction cup to the **left (1)** until it clicks to loosen and remove from the glass; twist to the **right (2)** until it clicks to lock it onto the glass.
- **Detach from dash cam:**
  1. Unscrew thumbscrew **"a"** to separate the suction cup arm from the mount pivot.
  2. Push the bottom of the suction cup rail **"b"** to the left with your thumb to slide the suction cup off the dash cam.

### Front Camera Installation (Page 7)
1. Before installation, check the camera's normal function, make sure you are using a high-speed Micro SD card (Class 10 or above), and format the card in the camera menu before recording.
2. Use the suction cup mount to install the **J06** dash cam on the windshield near the rearview mirror facing forward; adjust the lens angle for best coverage.
3. Adjust the lens angle for the best coverage over the hood and road ahead.
4. Connect the power cable to the camera and cigarette lighter; hide the rest of the cable in the gap of the interior trim board.

### Installing the Rear Camera (Pages 7–8)
- **Position 1 (Fig. 1):** For easy installation, install the rear camera on the inside of the rear windshield.
- **Position 2 (Fig. 2, recommended for reversing):** Install the rear camera near the license plate. Both rear viewing and reverse guidance images are sharp and clear; to use the reversing function, install the rear camera in this position.

---

## Operating Modes & Screen Icons (Pages 9–10)

### Operating Modes (Page 9)
The **J06** operates in 3 modes: **Video Recording Mode**, **Photo Mode**, and **Playback Mode**.
- **Long-press `Menu`** in standby to switch between modes (watch the icon in the top-left corner of the screen).
- **Video Recording Mode:** The camera automatically enters Video Recording Mode and starts recording when connected to a car charger and powered on. A **flashing red dot** in the top-left corner indicates recording is in progress. Press **OK** to stop or start recording.
- In all 3 operating modes, press **Menu** once for that mode's settings, press **Menu** twice for the **System Setting Menu**, use **UP/DOWN** to scroll, **OK** to confirm, and **Menu** again to exit.

### Video Mode Screen Icons (Page 10)

![Screen icons legend](manual/pages/10_screen_icons.jpg)

| # | Indicator | # | Indicator |
|---:|---|---:|---|
| **1** | Video Mode Icon | **8** | Parking Monitor |
| **2** | Loop Recording | **9** | LED Status (IR / Auto) |
| **3** | Exposure | **10** | Memory Card Status |
| **4** | HDR / WDR | **11** | Power Status |
| **5** | G-Sensor | **12** | Audio Status (Mic) |
| **6** | Recording Time | **13** | Time & Date |
| **7** | Resolution (`1080FHD`) | **14** | Video Mode (Recording dot & lock status) |

---

## Video Recording Menu (Pages 11–12)

| Page 11 | Page 12 |
| :---: | :---: |
| ![Video Recording Menu 1](manual/pages/11_video_menu_1.jpg) | ![Video Recording Menu 2](manual/pages/12_video_menu_2.jpg) |

- **Video Resolution:** Adjust recording resolution:
  - `3CH: 1080P + 720P + 480P`
  - `720P + 480P + 480P`
- **Loop Recording:** Set clip length to **Off / 1 / 3 minutes**. When storage is full, automatically overwrites the earliest unlocked file.
- **High Dynamic Range (HDR):** Turn on to optimize video quality with wider light range and image detail.
- **Exposure:** Adjust exposure value (EV) to change video brightness.
- **Audio Recording:** Turn ON / OFF audio recording in video.
- **Date & Time Stamp:** Enable / disable date and time watermark in video files.
- **Collision Sensitivity:** G-sensor detects significant or sudden shock/movement and automatically locks the current file from loop recording (**Low / Medium / High**).
- **Park Mode:** Protects your car after parking. When on, after the car stops and the camera turns off, it stays in standby; if shock/collision is detected, it automatically wakes, records a short video, and shuts down again. *(Note: Requires more power than the internal battery supports; an additional hardwire/drawdown cable is recommended.)*

---

## Photo Taking Mode (Page 13)

- **To take a photo:** Power on the J06, stop recording, **long-press `MENU`** to select Photo Mode, and press **`OK`** to take a photo (up to 10 MP noted here; 12 MP in spec table).
- **Photo Mode Menu** (press `MENU` once):
  - **Photo Resolution:** Up to 10 MP / 12 MP available.
  - **Image Stabilization:** Turn ON / OFF image stabilization.
  - **Date & Time Stamp:** Enable / disable date and time watermark on photos.

---

## Playback Mode (Page 14)

- **To enter Playback Mode:** Stop video recording, then **long-press `MENU` twice**.
- Use **UP / DOWN** to scroll through recorded videos/photos, and press **OK** to view/play.
- **Playback Menu** (press `MENU` once while viewing a file):
  - **Delete:** Delete the current file or delete all files.
  - **Protect:** Lock / Unlock the current file or Lock / Unlock all files.

---

## System Setting Menu (Page 15)

Press **`MENU` twice** in any mode (the wrench/tool icon highlights at the top-left):

- **Screen Saver:** Set inactivity timeout to automatically turn off the LCD display.
- **Auto Power Off Delay:** Set standby timeout to automatically power off the camera.
- **Frequency:** Set light frequency to **50Hz** or **60Hz** according to local mains power.
- **Beep Sound:** Turn button-press sound ON / OFF.
- **Language:** English / German / Chinese / Japanese *(spec table also lists French / Italian / Spanish)*.
- **Date & Time Stamp:** Set date and time (**UP/DOWN** to adjust numbers, **OK** to confirm/advance, **M** to exit).
- **Format Memory Card:** Format the inserted Micro SD card.
- **Reset to Default:** Restore factory default settings.
- **Firmware Version:** `N3D4C-J06-20230822` *(as printed in manual)*.
- **IR Night Vision:** Turn on or off the 4 IR LED lights next to the inside (cabin) camera.

---

## Specification (Page 16)

| Parameter | Specification |
|---|---|
| **Model** | `J06` |
| **Image Sensor** | High Resolution CMOS Sensor |
| **Screen** | 2.45 inch LCD Display |
| **Lens** | 170° High-Resolution Wide Angle Lens |
| **Video Resolution** | `1080P + 720P + 480P` / `720P + 480P + 480P` |
| **Video Format** | `MOV` |
| **Video Coding** | `H.264` |
| **Picture Format** | `JPG` |
| **Photo Resolution** | `12MP / 10MP / 8MP / 5MP / 3MP / 2MP / 1.3MP / VGA` |
| **Loop Recording** | Supported |
| **Power-On Recording** | Supported |
| **HDR** | Supported |
| **G-Sensor Lock** | Supported |
| **Language** | Chinese / English / Japanese / Deutsch / French / Italian / Spanish |
| **Audio Recording** | Built-in microphone, On / Off optional |
| **Storage** | Micro SD Card (up to 128 GB) |
| **Type-C Interface** | Type-C |
| **Operating System** | Windows 7/10 or MAC |
| **Internal Power** | Built-in Li-ion Battery |
| **External Power Supply** | `DC 5V / 1.5A` |
| **Storage Temperature** | `-4°F ~ 140°F (-20°C ~ 60°C)` |
| **Operating Temperature** | `14°F ~ 122°F (-10°C ~ 50°C)` |
