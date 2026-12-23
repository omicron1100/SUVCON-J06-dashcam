#include "dv17_fw.h"

/*
 * STUB 8 @ 0x040218c0 (free GC2053 unreachable code cave tail: 0x040218c0..0x04021938 = 120 B):
 * Hooked at app_main @ 0x04045cdc (replaces `call 0x04014c1a`, right after mnt/spiflash/res
 * is mounted and video_system is created, and right before usb_app or video_rec launches).
 *
 * Loads mnt/spiflash/res/uxmod.bin (path string stored at 0x04021674 in GC2053 cave) into
 * 0x05FF0000..0x05FFF000, validates the 16-byte XMOD header:
 *   [0] magic       = 0x444F4D58 ('XMOD')
 *   [1] load_addr   = 0x05FF0010
 *   [2] entry_addr  = uxmod_boot_init (inside 0x05FF0010..0x05FFF000)
 *   [3] payload_len = file_len - 16
 * flushes D-cache so I-cache fetches coherent instructions, closes the file, and calls entry_addr.
 * If uxmod.bin is absent or invalid, safely skips it and boots standard v7c!
 */
extern int  flen(void *fp);
extern void fw_config_load(int a0, int a1);
extern void fw_flush_dcache(void *ptr, int len);

#define STR_UXMOD_PATH  ((const char *)0x04021674u)  /* "mnt/spiflash/res/uxmod.bin" */
#define STR_MODE_R      ((const char *)0x04084ED6u)  /* stock "r" */
#define UXMOD_LOAD_BASE 0x05FF0000u
#define UXMOD_MAX_SIZE  0x0000F000u
#define UXMOD_MAGIC     0x444F4D58u                  /* 'XMOD' */

__attribute__((section(".text.entry")))
void stub8_uxmod_loader(int arg0, int arg1) {
    fw_config_load(arg0, arg1);

    void *fp = fopen(STR_UXMOD_PATH, STR_MODE_R);
    if (!fp) {
        return;
    }

    uint32_t n = (uint32_t)flen(fp);
    uint32_t entry = 0u;
    if (n > 16u && n <= UXMOD_MAX_SIZE) {
        volatile uint32_t *hdr = (volatile uint32_t *)UXMOD_LOAD_BASE;
        if ((uint32_t)fread(fp, (void *)hdr, n) == n &&
            hdr[0] == UXMOD_MAGIC &&
            hdr[3] == (n - 16u)) {
            fw_flush_dcache((void *)hdr, (int)n);
            entry = hdr[2];
        }
    }
    fclose(fp);

    if (entry != 0u) {
        ((void (*)(void))entry)();
    }
}
