/*
 * key_counter - smallest useful C mod: counts the key events usb_app sees, then hands every event to
 * the handler that was there before, so behaviour is unchanged.
 *
 * Hook: usb_app's ops table, event_handler slot (0x040827d8). In v7/v7b firmware that slot holds the
 * MENU-tap handler 0x04021530 (stock firmware: 0x04015546).
 * Check it live: build, `sudo python3 -I tools/jl_ram_patch.py --mod work/cmod/key_counter/key_counter.json`,
 * press keys on the Mass Storage screen, then read the `counts` symbol back with `--mod-read`.
 */
#include "dv17_mod.h"

#define USB_APP_EVENT_SLOT  0x040827d8u
#define PREV_HANDLER        0x04021530u   /* cave_usb_app_key (v7) */

struct key_counts {
    uint32_t magic;        /* 'KCNT' once the first event arrived */
    uint32_t events;       /* all events */
    uint32_t keys;         /* key events */
    uint8_t  last_key, last_event, _pad[2];
    uint32_t per_key[48];  /* by key code */
};
struct key_counts counts;

static int on_event(void *app, struct sys_event *e)
{
    counts.magic = 0x544E434B;
    counts.events++;
    if (e->type == SYS_KEY_EVENT) {
        counts.keys++;
        counts.last_key = e->value;
        counts.last_event = e->event;
        if (e->value < 48)
            counts.per_key[e->value]++;
    }
    return ORIG(int (*)(void *, struct sys_event *), PREV_HANDLER)(app, e);
}

MOD_HOOK_PTR(USB_APP_EVENT_SLOT, PREV_HANDLER, on_event);
