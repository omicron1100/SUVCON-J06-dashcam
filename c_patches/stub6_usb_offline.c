#include "dv17_fw.h"

/*
 * UX STUB 6 @ 0x04021650 (hooked at 0x04045fe2 on DEVICE_EVENT_OUT("usb0")).
 *
 * If USB is physically unplugged while the camera is in Dashcam/Photo/Playback
 * mode (or on the USB selection menu) with a bridge-held SAVED_USB_SLAVE handle,
 * close and clear SAVED_USB_SLAVE unconditionally before tail-calling strcmp().
 */
__attribute__((section(".text.entry")))
int stub6_usb_offline_cleanup(const char *cur_name, const char *usb_app_name) {
    uint32_t saved = SAVED_USB_SLAVE;
    if (saved != 0u) {
        SAVED_USB_SLAVE = 0u;
        server_close((void *)saved);
    }
    return strcmp(cur_name, usb_app_name);
}
