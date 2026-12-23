"""
fw_symbols.py - hand-identified names for the SUVCON / JieLi DV17 app image (N3J6-20240904,
sdram.apu loaded at 0x04000000).

This is the single source of truth for names:
  * tools/jl_fwmap.py uses it to label the call graph, disassembly and HTML explorer.
  * `jl_fwmap.py syms` regenerates c_patches/dv17_syms.ld from FUNCS + DATA, so C mods can call
    any function listed here by name (prototypes live in c_patches/dv17_fw.h).

Add a name only when there is evidence (a log string, a confirmed live test, or a clear calling
pattern). Put the evidence in the comment. Names ending in '?' are educated guesses; they are shown in
the map but not exported to the linker script.
"""

# address -> (name, comment)
FUNCS = {
    # --- libc / RTOS ---------------------------------------------------------------------------
    0x040035E2: ("printf", "log output"),
    0x04001754: ("puts", ""),
    0x04003708: ("malloc", ""),
    0x04004E20: ("free", ""),
    0x040058AC: ("fopen", ""),
    0x0400593A: ("flen", ""),
    0x0400598C: ("fread", ""),
    0x04005A76: ("fclose", ""),
    0x04005FE0: ("os_time_dly", "sleep in 10 ms OS ticks"),
    0x0407E256: ("strcmp", ""),
    0x0407E708: ("memcpy", ""),
    0x0407E7CA: ("memset", ""),

    # --- servers / devices ---------------------------------------------------------------------
    0x04005E40: ("server_close", ""),
    0x040100A4: ("server_open", "server_open(name, cfg)"),
    0x040078E8: ("dev_online", "dev_online(\"usb0\") etc."),
    0x04007F34: ("storage_device_ready", ""),
    0x04008100: ("unmount_sd_to_fs", ""),
    0x04015242: ("usb_slave_start", ""),

    # --- app framework (intents / events / timers) ---------------------------------------------
    0x0400863E: ("start_app", "start_app(struct intent *) - switches/notifies an app (name, action, data)"),
    0x04015382: ("get_current_app", ""),
    0x04009448: ("sys_event_notify", "posts a 20-byte event; drops key events while dispatch is busy (b[0x040c4bd6] & 6)"),
    0x0400DD98: ("sys_timeout_add", "sys_timeout_add(priv, cb, ms): one-shot; cb runs in the registering task"),
    0x0400E788: ("key_event_takeover", "routes key events to the UI task while a takeover window is open"),
    0x040458E6: ("app_main", "boot: mounts mnt/spiflash, upgrade check, video repair, boot screen (ani.sty), "
                             "video_system create, then usb_app (usb0 online) or video_rec; then the app_core message loop"),
    0x04005676: ("mount?", "mount(\"spiflash\", \"mnt/spiflash\", \"sdfile\", ...) in app_main"),
    0x04045DB8: ("app_core_sys_event_handler", "system-level key/device handler (after the current app's handler)"),

    # --- UI framework ----------------------------------------------------------------------------
    0x0400D244: ("ui_hide", "ui_hide(element id)"),
    0x0400DB60: ("ui_show", "ui_show(element id)"),
    0x04013AC2: ("ui_server_request?", "called with 0x2000001/0x2000003 + window id (boot/usb screens)"),

    # --- usb_app (USB mode: menu / Mass Storage / PC Camera) -------------------------------------
    0x040153B0: ("usb_app_state_machine", "ops[0]: intent actions 0x20001 show menu, 0x20002 set config \"usb:msd|uvc|rec\""),
    0x04015546: ("usb_app_event_handler", "ops[1]: key/device events while usb_app runs"),
    0x040136B4: ("usb_ui_mode_menu_onkey", "mode-select list onkey (OK click picks item, posts 0x20002)"),

    # --- boot / power-off screens --------------------------------------------------------------
    0x040139A4: ("boot_ui_onchange", "ani.sty boot element 0x0d525e5c; INIT(3) checks boot.mov, schedules power-on sound"),
    0x04013928: ("poweroff_ui_onchange", "ani.sty off element 0x0dc5ba26"),
    0x04013774: ("boot_mov_check?", "returns non-zero when boot.mov is usable"),
    0x04013814: ("play_poweron_sound", "timer callback, 300 ms after the boot screen INIT"),
    0x040064DC: ("poweroff_ui_done", "callback after the off screen: server_close + power off"),

    # --- custom code in the GC2053 cave (see docs/ARCHITECTURE.md 5.B) ---------------------------
    0x04021490: ("gc2053_check_killed", "custom: return -1"),
    0x040214A0: ("cave_stub2_usb_start", "custom"),
    0x04021530: ("cave_usb_app_key", "custom v7: MENU click -> 50 ms timer -> long-OK"),
    0x0402155C: ("cave_usb_app_key_cb", "custom v7"),
    0x04021564: ("cave_usb_menu_marker_check", "custom v7b: stay on menu only for STUB 3's marker"),
    0x040215D0: ("cave_stub5_usb_ui_key_filter", "custom"),
    0x040215E0: ("cave_stub1_usb_close", "custom"),
    0x04021650: ("cave_stub6_usb_offline", "custom"),
    0x040216E0: ("cave_stub3_long_ok_menu", "custom"),
    0x04021730: ("cave_usb_auto_ok_arm", "custom v7 (unreferenced since v7b)"),
    0x04021744: ("cave_usb_auto_ok_cb", "custom v7: post OK click"),
    0x0402175A: ("cave_post_key", "custom v7: post_key(key, event) via sys_event_notify"),
    0x04021790: ("cave_stub4_fd55_scsi", "custom: FD 55 remote key injection"),
    0x04021818: ("cave_sc2336_30fps", "custom"),
    0x04021850: ("cave_video_rec_start_guard", "custom"),
}

# address -> (name, c_type, comment)   (globals / tables; exported to the linker script too)
DATA = {
    0x040C4BD8: ("key_takeover_ptr", "uint32_t", "non-zero while a UI window owns key events"),
    0x040C59D4: ("usb_ui_onkey_slot", "void *", "usb_ui mode-menu element handler, onkey field"),
    0x040827D4: ("usb_app_ops", "void *[2]", "{state_machine, event_handler}"),
    0x040C52FC: ("ani_ui_handlers", "struct ui_handler[2]", "boot / power-off element handlers"),
    0x04428CD0: ("app_core_state", "uint8_t[]", "big app_core state block; +2289 usb mode byte"),
    0x040217F0: ("cave_saved_usb_slave", "uint32_t", "custom"),
    0x04021880: ("cave_osd_text", "char[32]", "custom OSD watermark template"),
}

# well-known strings (address -> name), handy in C as `extern const char STR_X[];`
STRINGS = {
    0x04085181: "STR_USB0",
    0x040854B4: "STR_USB_APP",
    0x040854BC: "STR_USB_MSD",
    0x04085877: "STR_VIDEO_REC",
    0x04085953: "STR_VIDEO_DEC",
    0x04085D18: "STR_VIDEO_PHOTO",
    0x04085D30: "STR_STORAGE_SD2",
    0x04086234: "STR_VIDEO_SYSTEM",
}

# key codes (measured on this camera, see docs/ARCHITECTURE.md)
KEYS = {12: "POWER", 13: "OK", 15: "MENU", 16: "MODE(no button)", 38: "LEFT", 40: "RIGHT"}

# C prototypes for the API exported to C mods (c_patches/dv17_api.h is generated from this).
# Only functions whose argument list is confirmed belong here.
PROTOS = {
    "printf": "int printf(const char *fmt, ...)",
    "puts": "int puts(const char *s)",
    "malloc": "void *malloc(unsigned int size)",
    "free": "void free(void *p)",
    "fopen": "void *fopen(const char *path, const char *mode)",
    "fread": "int fread(void *fp, void *buf, unsigned int len)",
    "fclose": "int fclose(void *fp)",
    "flen": "int flen(void *fp)",
    "os_time_dly": "void os_time_dly(unsigned int ticks_10ms)",
    "strcmp": "int strcmp(const char *a, const char *b)",
    "memcpy": "void *memcpy(void *dst, const void *src, unsigned int n)",
    "memset": "void *memset(void *dst, int c, unsigned int n)",
    "server_close": "void server_close(void *srv)",
    "server_open": "void *server_open(const char *name, void *cfg)",
    "dev_online": "int dev_online(const char *name)",
    "start_app": "int start_app(struct intent *it)",
    "get_current_app": "void *get_current_app(void)",
    "sys_event_notify": "void sys_event_notify(struct sys_event *ev)",
    "sys_timeout_add": "int sys_timeout_add(void *priv, void (*cb)(void *priv), unsigned int ms)",
    "key_event_takeover": "void key_event_takeover(int en, int from_key)",
    "ui_hide": "int ui_hide(unsigned int element_id)",
    "ui_show": "int ui_show(unsigned int element_id)",
    "usb_slave_start": "int usb_slave_start(int mode)",
}
