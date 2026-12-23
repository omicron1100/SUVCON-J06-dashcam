/*
 * dv17_mod.h - write firmware mods for the SUVCON / JieLi DV17 dash cam in C.
 *
 * A mod is one or more .c files built by tools/jl_cmod.py into a blob that is linked at a fixed RAM
 * address (default 0x05FF0000, the top 64 KiB of the 32 MiB SDRAM, above everything the heap has used
 * so far) plus a list of hooks. The hooks are the only places where firmware code or data changes:
 *
 *   MOD_HOOK_PTR(site, old, fn)   the 32-bit function pointer stored at `site` (an app ops table, a UI
 *                                 element handler {id, ontouch, onkey, onchange}, a vtable...) must
 *                                 currently be `old`; it is replaced by `fn`. Call `old` yourself to
 *                                 keep the stock behaviour (see ORIG()).
 *   MOD_HOOK_CALL(site, old, fn)  the 4-byte `call old` instruction at `site` is redirected to `fn`
 *                                 (through a 10-byte veneer when `fn` is out of branch range).
 *   MOD_INIT(fn)                  `void fn(void)` runs once, after the blob is loaded and before the
 *                                 hooks go live.
 *
 * Firmware functions are called through absolute function pointers (dv17_api.h), so a mod can live
 * anywhere in RAM. Find functions, handlers and hook sites with tools/jl_fwmap.py (or its HTML explorer
 * work/fwmap/index.html); names come from tools/fw_symbols.py.
 *
 * Rules of thumb:
 *   - Everything runs in the firmware's own tasks: never block for long in a key/UI handler.
 *   - Key events cannot be posted from inside key dispatch (sys_event_notify drops them); defer with
 *     sys_timeout_add(), as the v7 USB code does.
 *   - Keep `static` data small; .data/.bss live inside the blob.
 */
#ifndef DV17_MOD_H
#define DV17_MOD_H

#include <stdint.h>
#include <stddef.h>

/* ---- firmware structures (layouts confirmed on this firmware) -------------------------------- */
struct sys_event {              /* 20 bytes, posted with sys_event_notify() */
    uint8_t  type;              /* SYS_KEY_EVENT = 1 */
    uint8_t  _pad0[7];
    uint8_t  event;             /* KEY_EVENT_CLICK 0, KEY_EVENT_LONG 1 */
    uint8_t  value;             /* key code, KEY_* */
    uint8_t  _pad1[10];
};

struct intent {                 /* argument of start_app() and of every app's state machine */
    const char *name;           /* "video_rec", "usb_app", ... ; NULL = current app */
    uint32_t    action;         /* app specific, e.g. 0x2002 = video_rec "set config"; ACTION_BACK leaves */
    const void *data;           /* usually a short config key string ("res", "mic", "usb:msd") */
    uint32_t    exdata;         /* value for `data` */
};

struct element_key_event {      /* second argument of a UI element's onkey(ctrl, e) */
    uint8_t event;              /* KEY_EVENT_* */
    uint8_t value;              /* KEY_* */
};

/* UI element handler record, as found in the firmware's handler tables (jl_fwmap.py ui) */
struct ui_handler {
    uint32_t id;
    int (*ontouch)(void *ctrl, void *e);
    int (*onkey)(void *ctrl, struct element_key_event *e);   /* return 1 = handled, 0 = pass on */
    int (*onchange)(void *ctrl, int event, void *arg);       /* event 3 = INIT (seen in boot_ui_onchange) */
};

/* app ops: {state_machine, event_handler}; state machine states (strings in video_rec confirm them) */
enum app_state { APP_STA_CREATE = 0, APP_STA_START = 1, APP_STA_PAUSE = 2, APP_STA_RESUME = 3,
                 APP_STA_STOP = 4, APP_STA_DESTROY = 5 };
#define ACTION_BACK        0x0A1B2C00u   /* start_app({name, ACTION_BACK}) leaves that app */

#define SYS_KEY_EVENT      1
#define KEY_EVENT_CLICK    0
#define KEY_EVENT_LONG     1
#define KEY_POWER          12
#define KEY_OK             13
#define KEY_MENU           15
#define KEY_MODE           16           /* no physical button on this camera */
#define KEY_LEFT           38
#define KEY_RIGHT          40

#include "dv17_api.h"   /* generated: firmware functions, globals and strings */

/* Call the function a hook replaced: ORIG(int (*)(void *, struct element_key_event *), 0x040136b4)(c, e) */
#define ORIG(type, addr)   ((type)(uintptr_t)(addr))

/* ---- hooks (records go to the non-loaded .mod_hooks section; jl_cmod.py reads them) ----------- */
struct mod_hook { uint32_t kind, site, old; const void *fn; };
#define MOD_HOOK_KIND_PTR  1
#define MOD_HOOK_KIND_CALL 2
#define MOD_HOOK_KIND_INIT 3
#define _MOD_CAT2(a, b) a##b
#define _MOD_CAT(a, b) _MOD_CAT2(a, b)
#define _MOD_HOOK(kind, site, old, fn) \
    __attribute__((used, section(".mod_hooks"))) static const struct mod_hook \
    _MOD_CAT(_mod_hook_, __LINE__) = { (kind), (uint32_t)(site), (uint32_t)(old), (const void *)(fn) }
#define MOD_HOOK_PTR(site, old, fn)   _MOD_HOOK(MOD_HOOK_KIND_PTR, site, old, fn)
#define MOD_HOOK_CALL(site, old, fn)  _MOD_HOOK(MOD_HOOK_KIND_CALL, site, old, fn)
#define MOD_INIT(fn)                  _MOD_HOOK(MOD_HOOK_KIND_INIT, 0, 0, fn)

#endif
