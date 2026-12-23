# Firmware control-flow map (app image `sdram.apu`, N3J6-20240904)

This page is the high-level picture: which code runs in which state, and how control moves between states.
The details (every function, caller/callee, string and table) come from the generated map:

```bash
python3 -I tools/jl_fwmap.py build                 # -> work/fwmap/index.html (open in a browser) + fwmap.json
python3 -I tools/jl_fwmap.py func usb_app_state_machine
python3 -I tools/jl_fwmap.py tree app_main --depth 2   # call tree (use --up for callers)
python3 -I tools/jl_fwmap.py path app_main start_app   # shortest static call path
python3 -I tools/jl_fwmap.py apps | ui | intents | args start_app | dead | find 'usb'
python3 -I tools/jl_fwmap.py --image work/mod/final/sdram_custom.bin build   # map a patched image
```

`jl_fwmap.py` disassembles with JieLi's own `objdump`. It decodes the inline `tbb`/`tbh` switch tables (and
re-synchronises the disassembly after them), runs constant propagation inside each function (including
parallel `||` instruction pairs, whose halves both read the old register values) and names functions from
[tools/fw_symbols.py](../tools/fw_symbols.py) plus automatic names: `<app>_state_machine`, `ui_<id>_onkey`,
or a `name?` guess from a unique log string. Result on the stock image: 2,718 functions, of which only 49
(7.8 KB) are not reachable from the vectors, data tables or callbacks. Those are mostly init code and
asserts, so the image has no big dead areas to reuse.

## 1. The app model

The firmware is JieLi's "app_core" framework on a dual-core RTOS. Everything the user sees is one of
seven **apps**. Each app registers `{name, ops = {state_machine, event_handler}}` (table at `0x040c5f44`,
32 B per entry):

| App | state machine | event handler | role |
|---|---|---|---|
| `video_system` | `0x04020466` | - | system settings; created first at boot |
| `video_rec` | `0x0401e964` | `0x0401f246` | recording (default app) |
| `video_photo` | `0x0401c1a8` | `0x0401ca40` | photo mode |
| `video_dec` | `0x0401b37e` | `0x0401b752` | playback |
| `video_audio` | `0x0401805c` | `0x0401827a` | audio |
| `usb_app` | `0x040153b0` | `0x04015546` (v7: `0x04021530`) | USB menu / Mass Storage / PC Camera |
| `upgrade` | `0x040139fe` | `0x04013a4e` | SD-card firmware upgrade |

`start_app(struct intent *)` (`0x0400863e`) is the only way to switch apps or send them commands. An intent
is `{const char *name, u32 action, const void *data, u32 exdata}`. The target app's state machine is called
as `state_machine(app, state, intent)` with the states `CREATE 0, START 1, PAUSE 2, RESUME 3, STOP 4,
DESTROY 5` (the strings `"app_rec: APP_STA_CREATE"` etc. confirm the numbering). In `START` the app
switches on `intent->action`. Action `0x0a1b2c00` means "leave this app" (`ACTION_BACK`).

Common actions (from the 67 `start_app` sites, `jl_fwmap.py intents`):

| app | action | meaning (data / exdata) |
|---|---|---|
| `video_rec` | `0x2001` | enter recording mode |
| `video_rec` | `0x2002` | set a config item: data = key (`"res"`, `"mic"`, `"cyc"`, `"gra"`, `"mot"`, `"par"`, `"num"`, `"dat"`, `"exp"`, `"wdr"`, `"gap"`, `"two"`, `"lan"`...), exdata = value |
| `video_rec` | `0x2004` | menu open/close (`"opMENU:"`, `"exitMENU"`) |
| `video_rec` | `0x200a` | (from `0x04017dac`) |
| `video_photo` | `0x8002` / `0x8004` | set config / menu open-close |
| `video_dec` | `0x4001` / `0x4002` / `0x4004` | enter, (?), menu open/close |
| `video_system` | `0xfff001` / `0xfff002` | boot init / set system config (`"pro"`, `"aff"`, `"tvm"`, `"lag"`, `"fre"`, `"kvo"`) |
| `usb_app` | `0x20001` / `0x20002` | show the USB mode menu / set config `"usb:msd"`, `"usb:uvc"`, `"usb:rec"` |
| `upgrade` | `0x30001` | start an upgrade from `"sd2"` |

## 2. Boot sequence (`app_main`, `0x040458e6`)

```mermaid
flowchart TD
  R[reset 0x04000000: stacks, copy .data, zero .bss 0x040c71a0..0x04483360] --> SA[setup_arch / drivers]
  SA --> AM[app_main 0x040458e6]
  AM --> M[mount spiflash -> mnt/spiflash]
  M --> UP{upgrade file on SD?}
  UP -- yes --> UPG[start_app upgrade 0x30001]
  UP -- no --> REP[sys_file_video_repair: fix unfinished .MOV/.AVI]
  REP --> BOOT[open ui_server with mnt/spiflash/audlogo/ani.sty: boot screen + boot_ui_onchange -> power-on sound]
  BOOT --> VS[start_app video_system 0xfff001, then ACTION_BACK]
  VS --> U{dev_online usb0?}
  U -- yes --> USB[start_app usb_app 0x20001]
  U -- no --> REC[start_app video_rec 0x2001]
  USB --> LOOP[app_core message loop 0x04045d34]
  REC --> LOOP
```

- The power-on-while-plugged path (`0x04045cf0`) re-uses the intent from the `video_system` call, so its `data`
  still points at `"video_system"`. That's why v7b checks for the exact `"usb_app"` marker.
- `boot_ui_onchange` (`0x040139a4`) is the onchange handler of the boot element `0x0d525e5c` in `ani.sty`. On INIT
  (event 3) it checks `boot.mov`. If that is not usable it hides the movie element and shows the static logo, then
  arms `play_poweron_sound` with a 300 ms timer. Event 11 stops the sound.

## 3. Event flow (keys, USB, timers)

```mermaid
flowchart LR
  K[key / device driver] --> N[sys_event_notify 0x04009448]
  N -->|drops keys while dispatch busy| Q[app_core queue]
  Q --> L[app_core loop]
  L --> T{key takeover 0x040c4bd8 set?}
  T -- yes --> UI[UI task: focused element onkey]
  T -- no --> A[current app event_handler]
  A -- not handled --> S[app_core_sys_event_handler 0x04045db8]
  S --> D[usb0 online/offline, long-OK menu (STUB 3), power/charger, SD]
```

- **Key events** are 20-byte `sys_event`s: `type` 1, `event` at +8 (0 click, 1 long), key code at +9.
  The keys are POWER 12, OK 13, MENU 15, LEFT 38 and RIGHT 40. MENU only ever produces clicks.
- **Key takeover:** a UI window with a focused list (the USB mode menu, settings menus) sets the takeover. Keys
  then go to the UI task, where the element's `onkey` handles them first.
- **Timers:** `sys_timeout_add(priv, cb, ms)` (`0x0400dd98`) is a one-shot that runs `cb` in the task that
  registered it. Use it to post a key from inside a key handler, because a direct `sys_event_notify` would be
  dropped there.

## 4. UI structure

The UI server draws the windows and elements described in the `.sty` layout files (`res.res/ly.sty`, and
`audlogo.res/ani.sty` for the boot and off screens). Code attaches to elements through handler records
`{id, ontouch, onkey, onchange}`. 104 of these were found (`jl_fwmap.py ui`). 87 of them match an element in `ly.sty`
and 2 in `ani.sty`.

- **Element ids:** the top byte of an id is the element type in the layout. 3 is a layout/group, 5 a list/grid
  (menus), 8 a battery/icon, 9 a time display, `0xc` an animation and `0xd` a player/timer.
- **Window ids:** `0x020000nn` are windows. `0x02000000` is the recording screen, `0x02000001` photo,
  `0x02000002` playback ("dec mode onchange init") and `0x02000003` the USB screen.
- **Menu items:** each settings-menu list item has an `onkey` that turns the OK key into
  `start_app({app, 0x2002|0x8002|0xfff002, "<key>", value})`.
- **Show/hide:** `ui_show(id)` (`0x0400db60`) and `ui_hide(id)` (`0x0400d244`) show or hide elements.
  `jl_fwmap.py args` lists every call with a constant id.

To change what a screen or menu does, replace that element's handler pointer. To change what it looks like,
edit the layout resources (`.sty`, `menu.res`, `str.res`).

## 5. USB (`usb_app`)

- **Connect:** `usb0` online posts `usb_app 0x20001`. The state machine shows the menu window `0x02000003`.
  - **v7b:** the menu stays up only for STUB 3's `"usb_app"` marker (long-OK or a MENU tap).
  - Any other connect arms a 1 s timer that clicks OK, so the menu picks Mass Storage itself.
- **Menu pick:** `usb_ui_mode_menu_onkey` (`0x040136b4`) posts `0x20002 "usb:msd" | "usb:uvc" | "usb:rec"`.
  The state machine then starts the MSD or UVC slave.
- **Unplug:** `usb0` offline posts `ACTION_BACK` to `usb_app` (STUB 6 also closes the bridge). Recording resumes
  in `video_rec`.

See [ARCHITECTURE.md](ARCHITECTURE.md) §5 for every patch site and cave.

## 6. Writing changes in C

See [CUSTOMIZING.md §C mods](CUSTOMIZING.md#c-mods). In short:

- Write a `.c` file against [c_patches/dv17_mod.h](../c_patches/dv17_mod.h).
- Hook it in by replacing a handler pointer (`MOD_HOOK_PTR`) or a call (`MOD_HOOK_CALL`).
- Build it with `tools/jl_cmod.py`, then load it into the running camera with `jl_ram_patch.py --mod`.
