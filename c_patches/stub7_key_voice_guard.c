#include "dv17_fw.h"

/*
 * STUB 7 @ 0x040218a0 (GC2053 unreachable code cave):
 * Hooked via data pointer 0x040c5e84 (stock: 0x04009932 key_voice_event_handler).
 * Suppresses button beep audio while video recording is active
 * (VIDREC_STATE @ 0x0442DBE4 == 1 / VIDREC_STA_START) so pressing buttons
 * during recording never injects a beep into the video's audio track.
 */
extern void key_voice_event_handler(void *ev);

__attribute__((section(".text.entry")))
void stub7_key_voice_guard(void *ev) {
    if (*(volatile uint32_t *)0x0442DBE4u == 1u) {
        return;
    }
    key_voice_event_handler(ev);
}
