#include "dv17_fw.h"

/*
 * UX STUB 1 @ 0x040215e0 (hooked at 0x0401544a inside usb_app close).
 *
 * - In Mass Storage mode while USB stays plugged in (uvc_buf == 0):
 *   Mutes MSD LUN 0 so the camera safely owns SD2, stashes usb_slave in
 *   SAVED_USB_SLAVE, and keeps the 1224:2725 vendor SCSI bridge alive for
 *   live screen preview (FD 07) and remote keys (FD 55).
 * - In PC Camera mode while USB stays plugged in (uvc_buf != 0):
 *   Closes UVC cleanly and cancels the fake 3s OTG offline state (0x12 -> 2)
 *   written by usb0_stop (0x0402c8fe) so the OTG monitor does not kick the
 *   camera back to the USB selection menu 3 seconds later.
 * - On real physical unplug (dev_online("usb0") == 0):
 *   Standard stock server_close().
 */
__attribute__((section(".text.entry")))
void stub1_usb_close(void *usb_slave) {
    if (dev_online((const char *)0x04085181u)) {
        if (UVC_BUF_PTR == 0u) {
            MSD_DISK_ENABLED = 0u;
            SAVED_USB_SLAVE = (uint32_t)usb_slave;
            return;
        }
        SAVED_USB_SLAVE = 0u;
        server_close(usb_slave);
        if (USB0_OTG_STATE == 0x12u) {
            USB0_OTG_STATE = 2u;
            USB0_OTG_DELAY = 0u;
            USB0_OTG_OFFLINE_CNT = 0u;
        }
        return;
    }
    SAVED_USB_SLAVE = 0u;
    server_close(usb_slave);
}
