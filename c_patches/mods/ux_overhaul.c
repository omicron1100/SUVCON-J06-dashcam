/*
 * ux_overhaul.c - Simplified control flow, composite USB (MSD + UVC), and reordered settings
 * for the SUVCON / JieLi DV17 dashcam (tested against sdram_custom_v7c.bin).
 *
 * Pure MOD_HOOK_PTR hooks only: zero GC2053 cave bytes, zero I-cache-sensitive code patches.
 *
 * Features:
 *   1. Composite USB (MSD + UVC simultaneously):
 *      Plugging into a PC automatically exposes BOTH Mass Storage (SD card + UBOOT2.00/FD 55
 *      vendor SCSI) AND the 1080p@30fps UVC webcam on demand — zero USB mode switching!
 *   2. Auto-stop / auto-resume around MENU:
 *      Pressing MENU while recording pauses recording, opens Settings, and automatically
 *      resumes recording as soon as you exit Settings.
 *   3. Intuitive Settings navigation:
 *      - MENU tap on any settings tab exits straight back to Dashcam (never traps in a 2-tab loop).
 *      - Hold MENU (KEY_MODE) switches tabs cleanly between Video Settings <-> System Settings.
 *      - Reordered Video & System Settings (IR Night Vision #1, Audio/Loop/Exposure near top;
 *        Format/Reset/Version/Frequency/Language near bottom) matching ly.sty.
 *   4. Streamlined Dashcam <-> Playback (skips Photo mode):
 *      - Hold RIGHT in Dashcam mode jumps straight to Playback (auto-stopping recording).
 *      - Hold MENU when stopped toggles Dashcam <-> Playback directly (skipping Photo).
 *      - LEFT click cycles only the 3-4 clean camera preview layouts instead of 7-12.
 */
#include "dv17_mod.h"

/* ---- Firmware addresses verified on N3J6-20240904 / sdram_custom_v7c.bin --------------------- */

/* Hook slots (writable RAM function-pointer tables) */
#define SLOT_USB_APP_SM         0x040827D4u
#define ORIG_USB_APP_SM         0x040153B0u

#define SLOT_VIDREC_SM          0x04083600u
#define ORIG_VIDREC_SM          0x0401E964u

#define SLOT_VIDREC_EV          0x04083604u
#define ORIG_VIDREC_EV          0x0401F246u

#define SLOT_UI_REC_WIN_ONKEY   0x040C55E4u
#define ORIG_UI_REC_WIN_ONKEY   0x040125BCu

#define SLOT_UI_REC_MENU_ONKEY  0x040C5684u
#define ORIG_UI_REC_MENU_ONKEY  0x040113D0u

#define SLOT_UI_DEC_MENU_ONKEY  0x040C53B4u
#define ORIG_UI_DEC_MENU_ONKEY  0x0400E0D0u

#define SLOT_UI_SYS_MENU_ONKEY  0x040C58A4u
#define ORIG_UI_SYS_MENU_ONKEY  0x04012F60u

/* Additional firmware functions (not yet in dv17_api.h) */
typedef void *(*fn_dev_open_t)(const char *name, void *arg);
typedef int   (*fn_dev_ioctl_t)(void *dev, uint32_t cmd, uint32_t arg);
typedef void  (*fn_dev_close_t)(void *dev);
typedef int   (*fn_server_req_t)(void *srv, uint32_t req_type, void *req);
typedef int   (*fn_rec_stop_t)(uint32_t flag);
typedef int   (*fn_rec_start_t)(void);
typedef void  (*fn_disp_switch_t)(int cmd, int arg);
typedef int   (*fn_grid_sel_t)(void *ctrl);
typedef void  (*fn_void_t)(void);
typedef int   (*fn_int_void_t)(void);
typedef void  (*fn_unmount_t)(const char *path);

#define fw_dev_open         ORIG(fn_dev_open_t,    0x04000238u)
#define fw_dev_ioctl        ORIG(fn_dev_ioctl_t,   0x04005ADAu)
#define fw_dev_close        ORIG(fn_dev_close_t,   0x04004DB4u)
#define fw_server_request   ORIG(fn_server_req_t,  0x04009CF6u)
#define fw_storage_ready    ORIG(fn_int_void_t,    0x04007922u)
#define fw_unmount_sd       ORIG(fn_unmount_t,     0x04008100u)
#define fw_video_rec_stop   ORIG(fn_rec_stop_t,    0x0401E84Au)
#define fw_video_rec_start  ORIG(fn_rec_start_t,   0x0401DEA2u)
#define fw_disp_win_switch  ORIG(fn_disp_switch_t, 0x0401F0BAu)
#define fw_rec_grid_sel     ORIG(fn_grid_sel_t,    0x04010A64u)
#define fw_sys_grid_sel     ORIG(fn_grid_sel_t,    0x04012966u)
#define fw_rec_menu_exit    ORIG(fn_void_t,        0x0400ED34u)
#define fw_dec_menu_exit    ORIG(fn_void_t,        0x0400E3B0u)
#define fw_sys_menu_exit    ORIG(fn_void_t,        0x0400EDD4u)

/* Firmware runtime state globals */
#define APP_CORE_BASE       0x04428CD0u
#define VIDREC_BASE         0x0442CBD0u

#define REC_IN_MENU         (*(volatile uint8_t  *)(APP_CORE_BASE + 288u))
#define REC_MENU_LOCK_OK    (*(volatile uint8_t  *)(APP_CORE_BASE + 292u))
#define REC_MENU_ORIGIN     (*(volatile uint32_t *)(APP_CORE_BASE + 316u)) /* 1=rec, 2=photo, 3=dec */
#define REC_UI_IS_RECORDING (*(volatile uint8_t  *)(APP_CORE_BASE + 1940u)) /* UI mirror: 1 blocks opMENU */
#define REC_MENU_OPEN       (*(volatile uint8_t  *)(APP_CORE_BASE + 1943u)) /* 1 while in rec OR sys menu */
#define USB_STATE           (*(volatile uint8_t  *)(APP_CORE_BASE + 2288u))
#define USB_MODE            (*(volatile uint8_t  *)(APP_CORE_BASE + 2289u))
#define USB_SLAVE_HANDLE    (*(volatile uint32_t *)(APP_CORE_BASE + 2292u))
#define UVC_BUF_PTR         (*(volatile uint32_t *)(APP_CORE_BASE + 2304u))
#define UVC_BUF_LEN         (*(volatile uint32_t *)(APP_CORE_BASE + 2308u))
#define USB_IN_SLAVE_FLAG   (*(volatile uint8_t  *)(APP_CORE_BASE + 752u))
#define MSD_DISK_ENABLED    (*(volatile uint8_t  *)0x0442B150u)

#define VIDREC_STATE        (*(volatile uint32_t *)(VIDREC_BASE + 4116u)) /* 0x0442DBE4: 1=recording */
#define VIDREC_UVC_ONLINE   (*(volatile uint8_t  *)(VIDREC_BASE + 4595u))
#define VIDREC_CUR_DISP     (*(volatile uint8_t  *)(VIDREC_BASE + 4609u))

#define KEY_TAKEOVER_PTR    (*(volatile uint32_t *)0x040C4BD8u)
#define KEY_TAKEOVER_BYTE   (*(volatile uint8_t  *)0x040C4BD5u)
#define USB0_OTG_STATE      (*(volatile uint32_t *)0x040C7C10u)
#define USB0_OTG_DELAY      (*(volatile uint32_t *)0x040C7C18u)
#define USB0_OTG_OFF_CNT    (*(volatile uint16_t *)0x040C7C22u)
#define SAVED_USB_SLAVE     (*(volatile uint32_t *)0x040217F0u)

/* Stock read-only data pointers */
#define PTR_MSD_DEV_LIST    0x040C43E8u   /* { "sd2", ... } */
#define PTR_MSD_CALLBACK    0x04015562u
#define PTR_UVC_CAP_TABLE   0x040C45E0u   /* patched 1080p@30 capability table */
#define PTR_STR_USB_SERVER  ((const char *)0x04085B16u) /* "usb_server" */
#define PTR_STR_SLAVE       ((const char *)0x04085203u) /* "slave" */
#define PTR_STR_SD2         ((const char *)0x04084FFDu) /* "sd2" */
#define PTR_STR_VIDEO0_0    ((const char *)0x040856ACu) /* "video0.0" */
#define PTR_STR_OP_MENU     ((const char *)0x0408553Cu) /* "opMENU:" */
#define PTR_STR_EXIT_MENU   ((const char *)0x040856BEu) /* "exitMENU" */

/* UI element / window IDs */
#define UI_WIN_SYS_MENU     0x02000004u   /* System Settings window */
#define UI_LAYER_REC_MENU   0x0411B86Du   /* Video Settings layer */
#define UI_LAYOUT_REC_MENU  0x0340F4FFu   /* Video Settings inner layout */
#define UI_LAYER_PHOTO_MENU 0x044D38DAu
#define UI_LAYOUT_PHOTO_M   0x033F53C9u
#define UI_LAYER_DEC_MENU   0x0434C6B0u
#define UI_LAYOUT_DEC_MENU  0x033495A2u

/* ---- Mod persistent runtime state ------------------------------------------------------------ */
struct ux_diag {
    uint32_t magic;          /* 'UXOV' */
    uint32_t composite_ok;   /* 1 if composite MSD+UVC started cleanly */
    uint32_t composite_err;  /* non-zero error code if either request failed */
    uint32_t menu_autostop;  /* count of auto-stop MENU opens */
    uint32_t menu_autoresume;/* count of auto-resume MENU closes */
    uint32_t tab_switches;   /* count of Hold-MENU tab switches */
    uint32_t direct_playback;/* count of direct Dashcam->Playback jumps */
    uint32_t boot_loaded;    /* 1 if installed by boot-time stub8_uxmod_loader */
};
struct ux_diag diag = { 0x564F5855u, 0, 0, 0, 0, 0, 0, 0 };

static volatile uint8_t g_resume_rec_after_menu = 0;
static volatile uint8_t g_composite_active = 0;
static volatile uint8_t g_menu_exit_guard = 0;

static void clear_exit_guard_cb(void *priv)
{
    (void)priv;
    g_menu_exit_guard = 0u;
}

static void arm_menu_exit_guard(void)
{
    g_menu_exit_guard = 1u;
    sys_timeout_add(NULL, clear_exit_guard_cb, 450u);
}

/* ==============================================================================================
 * 1. COMPOSITE USB (Mass Storage + UVC 1080p30 Webcam simultaneously)
 * ============================================================================================== */

static void clear_fake_otg_offline(void)
{
    if (USB0_OTG_STATE == 0x12u) {
        USB0_OTG_STATE = 2u;
        USB0_OTG_DELAY = 0u;
        USB0_OTG_OFF_CNT = 0u;
    }
}

/*
 * Start composite USB: MSD (type=1, real sd2 SD card LUN + UBOOT2.00 SCSI) +
 * pure UVC (type=2, NOT 26 so usb_server does not wipe MSD state!).
 */
static int start_composite_usb(void)
{
    KEY_TAKEOVER_PTR = 0u;

    /* If a previous bridge-held handle exists, close it cleanly first so we re-enumerate composite */
    uint32_t saved = SAVED_USB_SLAVE;
    if (saved != 0u) {
        SAVED_USB_SLAVE = 0u;
        os_time_dly(15u);
        server_close((void *)saved);
        clear_fake_otg_offline();
        os_time_dly(15u);
    }

    if (USB_STATE == 1u)
        return 0;

    void *srv = (void *)USB_SLAVE_HANDLE;
    if (!srv) {
        srv = server_open(PTR_STR_USB_SERVER, (void *)PTR_STR_SLAVE);
        USB_SLAVE_HANDLE = (uint32_t)srv;
        if (!srv) {
            diag.composite_err = 1u;
            return -1;
        }
    }

    /* Request 1: Mass Storage (type = 1, real SD card LUN) */
    uint8_t msd_req[100];
    memset(msd_req, 0, sizeof(msd_req));
    *(uint16_t *)(msd_req + 0)  = 1u;                 /* USB_MASSSTORAGE_CLASS */
    *(uint8_t  *)(msd_req + 2)  = 0u;                 /* USB_STATE_SLAVE_CONNECT */
    *(uint32_t *)(msd_req + 4)  = 1u;                 /* 1 LUN */
    *(uint32_t *)(msd_req + 8)  = PTR_MSD_DEV_LIST;   /* {"sd2"} */
    *(uint32_t *)(msd_req + 16) = PTR_MSD_CALLBACK;

    void *sd = fw_dev_open(PTR_STR_SD2, NULL);
    if (sd) {
        fw_dev_ioctl(sd, 13u, 0u);
        fw_dev_close(sd);
    }

    int err = fw_server_request(srv, 1u, msd_req);
    if (err != 0) {
        diag.composite_err = 0x100u | (uint32_t)(err & 0xFF);
        return err;
    }

    /* Request 2: Pure UVC (type = 2 — bits 3 & 4 omitted so MSD LUN state is preserved!) */
    uint8_t uvc_req[100];
    memset(uvc_req, 0, sizeof(uvc_req));
    *(uint16_t *)(uvc_req + 0) = 2u;                  /* PURE USB_VIDEO_CLASS */
    *(uint8_t  *)(uvc_req + 2) = 0u;                  /* USB_STATE_SLAVE_CONNECT */
    *(uint32_t *)(uvc_req + 4) = (uint32_t)PTR_STR_VIDEO0_0;

    void *buf = (void *)UVC_BUF_PTR;
    if (!buf) {
        buf = malloc(0x100000u);
        UVC_BUF_PTR = (uint32_t)buf;
        if (!buf) {
            diag.composite_err = 2u;
            return -2;
        }
    }
    UVC_BUF_LEN = 0x100000u;
    *(uint8_t  *)(uvc_req + 8)  = 1u;                 /* camera enable */
    *(uint8_t  *)(uvc_req + 10) = 1u;                 /* format count */
    *(uint32_t *)(uvc_req + 20) = (uint32_t)buf;
    *(uint32_t *)(uvc_req + 24) = 0x100000u;
    *(uint32_t *)(uvc_req + 48) = PTR_UVC_CAP_TABLE;  /* 1080p@30fps UVC capability table */

    err = fw_server_request(srv, 1u, uvc_req);
    if (err != 0) {
        diag.composite_err = 0x200u | (uint32_t)(err & 0xFF);
        return err;
    }

    USB_STATE = 1u;
    USB_IN_SLAVE_FLAG = 1u;
    clear_fake_otg_offline();
    g_composite_active = 1u;
    diag.composite_ok = 1u;
    diag.composite_err = 0u;
    return 0;
}

static int hook_usb_app_sm(void *app, int state, struct intent *it)
{
    if (state == APP_STA_START && it && it->action == 0x20002u && it->data) {
        const char *cmd = (const char *)it->data;
        if (strcmp(cmd, STR_USB_MSD) == 0 || strcmp(cmd, "usb:uvc") == 0) {
            if (start_composite_usb() == 0) {
                USB_MODE = 1u;
                return 0;
            }
            /* Fallback to stock state machine if composite ever fails */
        }
    }
    if (state == APP_STA_STOP) {
        g_composite_active = 0u;
    }
    return ORIG(int (*)(void *, int, struct intent *), ORIG_USB_APP_SM)(app, state, it);
}

/* ==============================================================================================
 * 2. AUTO-STOP / AUTO-RESUME RECORDING AROUND SETTINGS MENU
 * ============================================================================================== */

static void resume_rec_timer_cb(void *priv)
{
    (void)priv;
    if (!g_resume_rec_after_menu)
        return;
    g_resume_rec_after_menu = 0;
    if (VIDREC_STATE != 1u && REC_IN_MENU == 0u) {
        fw_video_rec_start();
        diag.menu_autoresume++;
    }
}

static int hook_ui_rec_win_onkey(void *ctrl, struct element_key_event *e)
{
    /*
     * 1. After exiting Settings via MENU, swallow any bubbled/duplicate KEY_MENU for 450ms
     *    so the parent window (0x02000000) never immediately re-opens Settings.
     * 2. While recording, return 0 on KEY_MENU so stock ui_02000000_onkey does not swallow it
     *    before hook_vidrec_ev (in app_core) can stop recording and open Settings cleanly.
     */
    if (e->value == KEY_MENU && g_menu_exit_guard) {
        return 1;
    }
    if (e->event == KEY_EVENT_CLICK && e->value == KEY_MENU &&
        (REC_UI_IS_RECORDING == 1u || VIDREC_STATE == 1u)) {
        return 0;
    }
    return ORIG(int (*)(void *, struct element_key_event *), ORIG_UI_REC_WIN_ONKEY)(ctrl, e);
}

static void open_menu_timer_cb(void *priv)
{
    (void)priv;
    struct sys_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.type  = SYS_KEY_EVENT;
    ev.event = KEY_EVENT_CLICK;
    ev.value = KEY_MENU;
    sys_event_notify(&ev);
}

static int hook_vidrec_sm(void *app, int state, struct intent *it)
{
    int ret = ORIG(int (*)(void *, int, struct intent *), ORIG_VIDREC_SM)(app, state, it);

    if (state == APP_STA_START && it && it->action == 0x2004u && it->data &&
        strcmp((const char *)it->data, PTR_STR_EXIT_MENU) == 0) {
        if (g_resume_rec_after_menu) {
            sys_timeout_add(NULL, resume_rec_timer_cb, 250u);
        }
    } else if (state == APP_STA_STOP || state == APP_STA_DESTROY) {
        g_resume_rec_after_menu = 0u;
    }
    return ret;
}

/* ==============================================================================================
 * 3. STREAMLINED DASHCAM CONTROLS (Clean camera views, 1-press Playback, Skip Photo mode)
 * ============================================================================================== */

static void jump_to_playback(void)
{
    if (VIDREC_STATE == 1u) {
        fw_video_rec_stop(0u);
    }
    g_resume_rec_after_menu = 0u;
    diag.direct_playback++;

    struct intent it;
    memset(&it, 0, sizeof(it));
    it.action = ACTION_BACK;
    start_app(&it);

    memset(&it, 0, sizeof(it));
    it.name   = STR_VIDEO_DEC;
    it.action = 0x4001u;
    start_app(&it);
}

static void cycle_clean_camera_view(void)
{
    /*
     * Stock disp_win_switch(1, 0) increments VIDREC_CUR_DISP by 1 and wraps across 4 views
     * (without rear UVC) or 7 views (5..11 with rear UVC).
     * Pick only the genuinely useful views:
     *   - With rear UVC:    5 (All 3) -> 9 (Front) -> 11 (Rear) -> 10 (Cabin) -> 5
     *   - Without rear UVC: 0 (Front+Cabin) -> 2 (Front) -> 3 (Cabin) -> 0
     */
    uint8_t cur = VIDREC_CUR_DISP;
    uint8_t next;
    if (VIDREC_UVC_ONLINE) {
        if (cur == 5u)       next = 9u;
        else if (cur == 9u)  next = 11u;
        else if (cur == 11u) next = 10u;
        else                 next = 5u;
    } else {
        if (cur == 0u)       next = 2u;
        else if (cur == 2u)  next = 3u;
        else                 next = 0u;
    }
    /* disp_win_switch(1, 0) advances cur by +1, so pre-load (next - 1) */
    VIDREC_CUR_DISP = (uint8_t)(next - 1u);
    fw_disp_win_switch(1, 0);
}

static int hook_vidrec_ev(void *app, struct sys_event *e)
{
    if (e->type == SYS_KEY_EVENT) {
        /* Swallow any duplicate/lagged KEY_MENU right after exiting Settings */
        if (e->value == KEY_MENU && g_menu_exit_guard) {
            return 1;
        }
        /* While any Settings menu is open, consume KEY_MODE so app_core never switches apps! */
        if (REC_IN_MENU || REC_MENU_OPEN || KEY_TAKEOVER_PTR) {
            if (e->value == KEY_MODE)
                return 1;
            return ORIG(int (*)(void *, struct sys_event *), ORIG_VIDREC_EV)(app, e);
        }
        /* MENU click while recording: stop recording cleanly in app_core, then open Settings 200ms later */
        if (e->event == KEY_EVENT_CLICK && e->value == KEY_MENU && VIDREC_STATE == 1u) {
            fw_video_rec_stop(0u);
            g_resume_rec_after_menu = 1u;
            diag.menu_autostop++;
            sys_timeout_add(NULL, open_menu_timer_cb, 200u);
            return 1;
        }
        /* LEFT click: cycle clean camera preview layouts */
        if (e->event == KEY_EVENT_CLICK && e->value == KEY_LEFT) {
            cycle_clean_camera_view();
            return 1;
        }
        /* LONG_RIGHT: 1-press jump straight to Playback (auto-stops recording if active) */
        if (e->event == KEY_EVENT_LONG && e->value == KEY_RIGHT) {
            jump_to_playback();
            return 1;
        }
        /* KEY_MODE (Hold MENU) when NOT recording: jump straight to Playback (skip Photo!) */
        if (e->event == KEY_EVENT_CLICK && e->value == KEY_MODE && VIDREC_STATE != 1u) {
            jump_to_playback();
            return 1;
        }
    }
    return ORIG(int (*)(void *, struct sys_event *), ORIG_VIDREC_EV)(app, e);
}

/* ==============================================================================================
 * 4. REORDERED SETTINGS + INTUITIVE MENU (Tap = Exit, Hold = Switch Tab)
 * ============================================================================================== */

/*
 * Reordered Video Settings layout IDs (matches tools/jl_ux_res.py Page 0 row order):
 *   0: Audio Recording (mic)         <- stock 4 (0x03079b25)
 *   1: Loop Recording (cyc)          <- stock 1 (0x03e92fd5)
 *   2: Exposure (exp)                <- stock 3 (0x034e34c2)
 *   3: High Dynamic Range (wdr)      <- stock 2 (0x034f9770)
 *   4: Date & Time Stamp (dat)       <- stock 5 (0x03a001df)
 *   5: Collision Sensitivity (gra)   <- stock 6 (0x03950b53)
 *   6: Park Mode (par)               <- stock 7 (0x03670abb)
 *   7: Video Resolution (res)        <- stock 0 (0x03d42e2e)
 */
static const uint32_t REC_MENU_LAYOUTS[8] = {
    0x03079B25u,
    0x03E92FD5u,
    0x034E34C2u,
    0x034F9770u,
    0x03A001DFu,
    0x03950B53u,
    0x03670ABBu,
    0x03D42E2Eu,
};

/*
 * Reordered System Settings layout IDs (matches tools/jl_ux_res.py Page 4 row order):
 *   0: IR Night Vision (rled)        <- stock 8 (0x0317dbb1)
 *   1: Screen Saver (pro)            <- stock 0 (0x03b5c5ff)
 *   2: Beep Sound (kvo)              <- stock 2 (0x03140954)
 *   3: Date & Time Setup (rtc)       <- stock 4 (0x03ea103b)
 *   4: Format Memory Card (frm)      <- stock 5 (0x03d0cc59)  [SD online check!]
 *   5: Frequency (fre)               <- stock 1 (0x0397af6b)
 *   6: Language (lag)                <- stock 3 (0x03a42318)
 *   7: Reset to Default (def)        <- stock 6 (0x03f0dee1)
 *   8: Firmware Version (ver)        <- stock 7 (0x031d10e3)
 */
static const uint32_t SYS_MENU_LAYOUTS[9] = {
    0x0317DBB1u,
    0x03B5C5FFu,
    0x03140954u,
    0x03EA103Bu,
    0x03D0CC59u,
    0x0397AF6Bu,
    0x03A42318u,
    0x03F0DEE1u,
    0x031D10E3u,
};
#define SYS_IDX_FORMAT 4u

static int hook_rec_menu_onkey(void *ctrl, struct element_key_event *e)
{
    if (e->event != KEY_EVENT_CLICK)
        return 0;
    uint8_t k = e->value;
    if (k == KEY_MENU) {
        /* Tap MENU -> Exit Settings immediately (guard against bubble/re-open for 450ms!) */
        arm_menu_exit_guard();
        fw_rec_menu_exit();
        REC_MENU_LOCK_OK = 0u;
        KEY_TAKEOVER_PTR = 0u;
        KEY_TAKEOVER_BYTE = 1u;
        return 1;
    }
    if (k == KEY_MODE) {
        /* Hold MENU -> Switch to System Settings tab */
        diag.tab_switches++;
        ui_show(UI_WIN_SYS_MENU);
        ui_hide(UI_LAYER_REC_MENU);
        return 1;
    }
    if (k == KEY_OK) {
        int sel = fw_rec_grid_sel(ctrl);
        if (sel >= 0 && sel < 8) {
            ui_show(REC_MENU_LAYOUTS[sel]);
        }
        return 1;
    }
    return 0; /* let grid handle LEFT (Up) and RIGHT (Down) scrolling */
}

static int hook_dec_menu_onkey(void *ctrl, struct element_key_event *e)
{
    if (e->event == KEY_EVENT_CLICK && e->value == KEY_MENU) {
        /* Tap MENU -> Exit Playback Settings straight back to Playback */
        fw_dec_menu_exit();
        KEY_TAKEOVER_PTR = 0u;
        KEY_TAKEOVER_BYTE = 1u;
        *(volatile uint8_t *)(APP_CORE_BASE + 8644u) = 0u;
        return 1;
    }
    /* Hold MENU (KEY_MODE=16) or OK/LEFT/RIGHT -> stock handler (switches to System tab or opens item) */
    return ORIG(int (*)(void *, struct element_key_event *), ORIG_UI_DEC_MENU_ONKEY)(ctrl, e);
}

static int hook_sys_menu_onkey(void *ctrl, struct element_key_event *e)
{
    if (e->event != KEY_EVENT_CLICK)
        return 0;
    uint8_t k = e->value;
    if (k == KEY_MENU) {
        /* Tap MENU -> Exit Settings cleanly (guard against bubble/re-open for 450ms!) */
        arm_menu_exit_guard();
        fw_sys_menu_exit();
        REC_MENU_LOCK_OK = 0u;
        return 1;
    }
    if (k == KEY_MODE) {
        /* Hold MENU -> Switch back to the mode settings tab (Video / Photo / Playback) */
        diag.tab_switches++;
        ui_hide(UI_WIN_SYS_MENU);
        uint32_t origin = REC_MENU_ORIGIN;
        if (origin == 2u) {
            ui_show(UI_LAYER_PHOTO_MENU);
            ui_show(UI_LAYOUT_PHOTO_M);
        } else if (origin == 3u) {
            ui_show(UI_LAYER_DEC_MENU);
            ui_show(UI_LAYOUT_DEC_MENU);
            *(volatile uint8_t *)(APP_CORE_BASE + 8644u) = 1u;
        } else {
            ui_show(UI_LAYER_REC_MENU);
            ui_show(UI_LAYOUT_REC_MENU);
            REC_IN_MENU = 1u;
        }
        return 1;
    }
    if (k == KEY_OK) {
        int sel = fw_sys_grid_sel(ctrl) & 0xFF;
        if (sel >= 0 && sel < 9) {
            if ((uint32_t)sel == SYS_IDX_FORMAT) {
                if (!dev_online(PTR_STR_SD2) && !fw_storage_ready()) {
                    puts("format sd offline !");
                    return 1;
                }
            }
            ui_show(SYS_MENU_LAYOUTS[sel]);
        }
        return 1;
    }
    if (k == KEY_LEFT || k == KEY_RIGHT) {
        REC_IN_MENU = 1u;
        return 0; /* let grid scroll */
    }
    return 0;
}

/* ---- Boot-time hook installer (called by stub8_uxmod_loader after loading uxmod.bin) --------- */
static void install_ptr_hook(uint32_t slot, uint32_t expected_orig, uint32_t target)
{
    volatile uint32_t *p = (volatile uint32_t *)slot;
    if (*p == expected_orig) {
        *p = target;
    }
}

void uxmod_boot_init(void)
{
    install_ptr_hook(SLOT_USB_APP_SM,        ORIG_USB_APP_SM,        (uint32_t)hook_usb_app_sm);
    install_ptr_hook(SLOT_VIDREC_SM,         ORIG_VIDREC_SM,         (uint32_t)hook_vidrec_sm);
    install_ptr_hook(SLOT_VIDREC_EV,         ORIG_VIDREC_EV,         (uint32_t)hook_vidrec_ev);
    install_ptr_hook(SLOT_UI_REC_WIN_ONKEY,  ORIG_UI_REC_WIN_ONKEY,  (uint32_t)hook_ui_rec_win_onkey);
    install_ptr_hook(SLOT_UI_REC_MENU_ONKEY, ORIG_UI_REC_MENU_ONKEY, (uint32_t)hook_rec_menu_onkey);
    install_ptr_hook(SLOT_UI_DEC_MENU_ONKEY, ORIG_UI_DEC_MENU_ONKEY, (uint32_t)hook_dec_menu_onkey);
    install_ptr_hook(SLOT_UI_SYS_MENU_ONKEY, ORIG_UI_SYS_MENU_ONKEY, (uint32_t)hook_sys_menu_onkey);
    diag.boot_loaded = 1u;
}

/* ---- Hook declarations (all pure MOD_HOOK_PTR) ----------------------------------------------- */
MOD_HOOK_PTR(SLOT_USB_APP_SM,        ORIG_USB_APP_SM,        hook_usb_app_sm);
MOD_HOOK_PTR(SLOT_VIDREC_SM,         ORIG_VIDREC_SM,         hook_vidrec_sm);
MOD_HOOK_PTR(SLOT_VIDREC_EV,         ORIG_VIDREC_EV,         hook_vidrec_ev);
MOD_HOOK_PTR(SLOT_UI_REC_WIN_ONKEY,  ORIG_UI_REC_WIN_ONKEY,  hook_ui_rec_win_onkey);
MOD_HOOK_PTR(SLOT_UI_REC_MENU_ONKEY, ORIG_UI_REC_MENU_ONKEY, hook_rec_menu_onkey);
MOD_HOOK_PTR(SLOT_UI_DEC_MENU_ONKEY, ORIG_UI_DEC_MENU_ONKEY, hook_dec_menu_onkey);
MOD_HOOK_PTR(SLOT_UI_SYS_MENU_ONKEY, ORIG_UI_SYS_MENU_ONKEY, hook_sys_menu_onkey);
