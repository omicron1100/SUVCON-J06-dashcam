#ifndef DV17_FW_H
#define DV17_FW_H

#include <stdint.h>
#include <stddef.h>

/* Firmware functions (linked via dv17_syms.ld) */
extern int   printf(const char *fmt, ...);
extern int   puts(const char *s);
extern void *malloc(size_t sz);
extern void  free(void *p);
extern void *fopen(const char *path, const char *mode);
extern int   fread(void *fp, void *buf, size_t len);
extern int   fclose(void *fp);
extern void  server_close(void *srv);
extern void  os_time_dly(uint32_t ticks);  /* 1 tick = 10 ms */
extern int   dev_online(const char *name);
extern int   storage_device_ready(uint32_t timeout);
extern void  unmount_sd_to_fs(const char *path);
extern int   start_app(void *intent);
extern void  sys_event_notify(void *ev);
extern int   ui_hide(uint32_t id);
extern int   ui_show(uint32_t id);
extern void  key_event_takeover(int en, int from_key);
extern int   usb_slave_start(int mode);
extern void *get_current_app(void);
extern int   strcmp(const char *a, const char *b);
extern void *memcpy(void *dst, const void *src, size_t n);
extern void *memset(void *dst, int c, size_t n);

/* Key codes & events */
#define SYS_KEY_EVENT     1
#define KEY_EVENT_CLICK   0
#define KEY_EVENT_LONG    1
#define KEY_EVENT_HOLD    2
#define KEY_EVENT_UP      3

#define KEY_POWER         12
#define KEY_OK            13
#define KEY_MENU          15
#define KEY_MODE          16
#define KEY_UP            38
#define KEY_DOWN          40

/* Runtime globals in SDRAM */
#define KEY_TAKEOVER_PTR      (*(volatile uint32_t *)0x040C4BD8u)
#define USB0_OTG_STATE        (*(volatile uint32_t *)0x040C7C10u) /* 2=SLAVE_ONLINE, 0x12=FORCED_OFFLINE */
#define USB0_OTG_DELAY        (*(volatile uint32_t *)0x040C7C18u) /* 30ms OTG timer delay ticks */
#define USB0_OTG_OFFLINE_CNT  (*(volatile uint16_t *)0x040C7C22u) /* debounce counter for real unplug */

#define BACKLIGHT_SLEEP       (*(volatile uint8_t  *)0x04428CD1u)
#define USB_STATE             (*(volatile uint8_t  *)0x044295C0u)
#define USB_MODE              (*(volatile uint8_t  *)0x044295C1u)
#define USB_SLAVE_HANDLE      (*(volatile uint32_t *)0x044295C4u)
#define UVC_BUF_PTR           (*(volatile uint32_t *)0x044295D0u)
#define MSD_DISK_ENABLED      (*(volatile uint8_t  *)0x0442B150u)

/* Custom UX bridge state slot in disabled GC2053 cave */
#define SAVED_USB_SLAVE       (*(volatile uint32_t *)0x040217F0u)

#endif
