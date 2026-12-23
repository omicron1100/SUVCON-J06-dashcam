TC     ?= ../toolchain/jieli-linux-toolchains-20260730.1/pi32v2/bin
CC      = $(TC)/clang
LD      = $(TC)/ld
OBJCOPY = $(TC)/objcopy
OBJDUMP = $(TC)/objdump
CFLAGS  = -target pi32v2 -Os -ffreestanding -fno-builtin -Wall -Wextra

BUILD   = build

.PHONY: all clean verify

all: $(BUILD)/stub1_usb_close.bin $(BUILD)/stub2_usb_start.bin $(BUILD)/stub6_usb_offline.bin $(BUILD)/stub7_key_voice_guard.bin $(BUILD)/stub8_uxmod_loader.bin

$(BUILD):
	mkdir -p $(BUILD)

define BUILD_STUB
$(BUILD)/$(1).bin: $(1).c dv17_fw.h dv17_syms.ld | $(BUILD)
	$$(CC) $$(CFLAGS) -c $(1).c -o $(BUILD)/$(1).o
	printf 'INCLUDE dv17_syms.ld\nPROVIDE(key_voice_event_handler = 0x04009932);\nPROVIDE(fw_config_load = 0x04014c1a);\nPROVIDE(fw_flush_dcache = 0x04047e0e);\nSECTIONS { . = $(2); .text : { *(.text.entry) *(.text*) } }\n' > $(BUILD)/$(1).ld
	$$(LD) -T $(BUILD)/$(1).ld $(BUILD)/$(1).o -o $(BUILD)/$(1).elf
	$$(OBJCOPY) -O binary -j .text $(BUILD)/$(1).elf $$@
	@printf '  %-22s @ $(2) -> %3d bytes\n' '$(1)' $$$$(wc -c < $$@)
endef

$(eval $(call BUILD_STUB,stub1_usb_close,0x040215e0))
$(eval $(call BUILD_STUB,stub2_usb_start,0x040214a0))
$(eval $(call BUILD_STUB,stub6_usb_offline,0x04021650))
$(eval $(call BUILD_STUB,stub7_key_voice_guard,0x040218a0))
$(eval $(call BUILD_STUB,stub8_uxmod_loader,0x040218b8))

verify: all
	python3 -c 'import sys; sys.path.insert(0, "../tools"); import jl_ram_patch as rp; \
	assert open("build/stub1_usb_close.bin","rb").read() == rp.UX_STUB1_NEW, "stub1 mismatch!"; \
	assert open("build/stub2_usb_start.bin","rb").read() == rp.UX_STUB2_NEW, "stub2 mismatch!"; \
	assert open("build/stub6_usb_offline.bin","rb").read() == rp.UX_STUB6_NEW, "stub6 mismatch!"; \
	assert open("build/stub7_key_voice_guard.bin","rb").read() == rp.KEY_BEEP_GUARD_STUB_NEW, "stub7 mismatch!"; \
	assert open("build/stub8_uxmod_loader.bin","rb").read() == rp.UXMOD_LOADER_STUB_NEW, "stub8 mismatch!"; \
	print("C STUBS VERIFY OK: stub1, stub2, stub6, stub7, stub8 match tools/jl_ram_patch.py byte-for-byte!")'

clean:
	rm -rf $(BUILD)
