#include "dv17_fw.h"

/*
 * UX STUB 2 @ 0x040214a0 (hooked at 0x04015534 inside usb_app start).
 *
 * - Always unlocks key_event_takeover so physical/remote buttons remain active
 *   after selecting Mass Storage or PC Camera.
 * - Re-entering Mass Storage (mode == 1) with SAVED_USB_SLAVE != 0:
 *   Unmounts SD2 from the camera and unmutes LUN 0 on the existing bridge handle.
 * - Switching from MSD bridge to PC Camera (mode == 2):
 *   Waits 150ms for any in-flight SCSI/FD 55 transfer to finish, closes the
 *   saved MSD handle, cancels the fake 3s OTG offline state (0x12 -> 2) set by
 *   usb0_stop (0x0402c8fe), waits 150ms for clean host disconnect, and starts
 *   usb_slave_start(2) cleanly.
 */
__attribute__((section(".text.entry")))
void stub2_usb_start(uint32_t mode) {
    KEY_TAKEOVER_PTR = 0u;
    uint32_t saved = SAVED_USB_SLAVE;
    if (saved != 0u) {
        if (mode == 1u) {
            unmount_sd_to_fs((const char *)0x04085d30u);
            USB_SLAVE_HANDLE = saved;
            USB_STATE = 1u;
            MSD_DISK_ENABLED = 1u;
            SAVED_USB_SLAVE = 0u;
            return;
        }
        SAVED_USB_SLAVE = 0u;
        os_time_dly(15u);
        server_close((void *)saved);
        if (USB0_OTG_STATE == 0x12u) {
            USB0_OTG_STATE = 2u;
            USB0_OTG_DELAY = 10u;
            USB0_OTG_OFFLINE_CNT = 0u;
        }
        os_time_dly(15u);
    }
    usb_slave_start((int)mode);
    if (USB0_OTG_STATE == 0x12u) {
        USB0_OTG_STATE = 2u;
        USB0_OTG_DELAY = 0u;
        USB0_OTG_OFFLINE_CNT = 0u;
    }
}
