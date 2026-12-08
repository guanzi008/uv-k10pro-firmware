HOST_CC ?= cc
CROSS_COMPILE ?= arm-none-eabi-
PYTHON ?= python3
BUILD ?= build
KEYPAD ?= 1
HSE_HZ ?= 16000000
FW_VERSION := K10V7
BK_SPECTRUM ?= 1
DOPPLER ?= 0
CW ?= 1
FT8 ?= 1
BK1080 ?= 0
SI4732 ?= $(if $(filter 1,$(BK1080)),0,1)
WX ?= 1
APRS ?= 1
FEATURES = BK_SPECTRUM DOPPLER CW FT8 SI4732 WX APRS
ENABLED = $(foreach name,$(FEATURES),$(if $(filter 1,$($(name))),$(name)))
# 严格检查设置，避免拼错开关值后仍然产生一个看似可用的升级包。
$(foreach name,$(FEATURES) BK1080 KEYPAD,$(if $(and $(filter 1,$(words $($(name)))),$(filter 0 1,$($(name)))),,$(error $(name) must be 0 or 1)))
STOCK ?= ../reference/K10PRO_CHI_v8.01.49_publish.bin
NOR ?=
V6_FONTS ?=
APK ?=

FT8_LIB = third_party/ft8_lib
LOSEHU = third_party/losehu
K10 = third_party/k10pro
BSP = $(K10)/firmware
CPU = -mcpu=cortex-m0plus -mthumb -mfloat-abi=soft
INCLUDES = -Iinclude -Isrc -Iboard -I$(BSP)/include -I$(FT8_LIB) -I$(LOSEHU)
DEFINES = -DFTX_NO_LOGGING -DFTX_INTEGER_LDPC -DK10_COMPACT_ORBIT -DK10_ENABLE_KEYPAD=$(KEYPAD) -DK10_HSE_HZ=$(HSE_HZ)
DEFINES += -DK10_VERSION='"$(FW_VERSION)"'
DEFINES += $(foreach name,$(FEATURES),-DK10_FEATURE_$(name)=$($(name)))
DEFINES += -DK10_FEATURE_BK1080=$(BK1080)
WARN = -Wall -Wextra -Wformat=2
# 让 M0+ 以共同基址读取相邻变量，减少文字池和装址指令。每个函数仍可单独裁剪。
ARM_FLAGS = $(CPU) -std=c11 -Os -g -ffunction-sections -fsection-anchors -fstack-usage \
            -fno-common -fno-unwind-tables -fno-asynchronous-unwind-tables
HOST_FLAGS ?= -O2 -g
FT8_WARN = -Wno-unused-function -Wno-unused-variable -Wno-unused-parameter

DSP =
ifneq ($(filter 1,$(BK_SPECTRUM) $(SI4732)),)
DSP += src/spectrum.c
endif
# FT8 和多普勒共用 UTC 解析，CW 和 FT8 共用音频滤波器。
ifneq ($(filter 1,$(DOPPLER) $(FT8) $(APRS)),)
DSP += src/gnss.c src/fields.c
endif
ifneq ($(filter 1,$(CW) $(FT8)),)
DSP += src/goertzel.c
endif
ifneq ($(filter 1,$(CW) $(FT8) $(DOPPLER)),)
DSP += src/orbit_math.c
endif
ifeq ($(DOPPLER),1)
DSP += src/doppler.c $(LOSEHU)/sgp.c $(LOSEHU)/vec.c
endif
ifeq ($(CW),1)
DSP += src/cw.c
endif
ifeq ($(FT8),1)
DSP += src/ft8_rx.c src/ft8_ldpc.c $(addprefix $(FT8_LIB)/,constants.c crc.c decode.c message.c text.c)
TEST_ENCODER = $(FT8_LIB)/encode.c
endif
BSP_SRC = $(filter-out $(BSP)/src/si4732.c,$(wildcard $(BSP)/src/*.c))
ifeq ($(SI4732),1)
BSP_SRC += $(BSP)/src/si4732.c
endif
APP = src/softfp_arithmetic.c src/softfp_compare.c src/main.c src/key_lock.c src/panel.c src/channels.c src/channel_display.c src/decimal.c src/channel_scan.c src/voice_tx.c src/contact_menu.c \
      src/settings.c src/memory_menu.c src/factory_menu.c src/name_editor.c
SOFTFP = $(addprefix third_party/compiler-rt/,addsf3.c mulsf3.c fp_mode.c)
OBJECTS = $(patsubst %.c,$(BUILD)/arm/%.o,$(APP) $(DSP) $(wildcard board/*.c) $(BSP_SRC) $(SOFTFP)) \
          $(BUILD)/arm/src/softfp_sub.o $(BUILD)/arm/src/idiv.o $(BUILD)/arm/startup.o
HEADERS = $(wildcard include/*.h board/*.h src/*.h $(BSP)/include/k10/*.h $(FT8_LIB)/*.h $(LOSEHU)/*.h)
ELF = $(BUILD)/k10pro-v7.elf
RAW = $(BUILD)/k10pro-v7.raw.bin
CPS = $(BUILD)/K10PRO_V7_CPS.bin

.PHONY: all arm cps test verify features verify-configs compare-stock replay-stock-aircopy FORCE
.DELETE_ON_ERROR:
all: arm

features:
	@printf '%s\n' $(foreach name,$(FEATURES) BK1080 KEYPAD HSE_HZ,'$(name)=$($(name))')

arm: $(ELF)
	$(CROSS_COMPILE)size $(ELF)
	@test -z "$$($(CROSS_COMPILE)nm -u $(ELF))"

cps: $(CPS)

$(CPS): $(RAW) tools/fwtool.py tools/verify_image.py
	$(PYTHON) -B tools/fwtool.py pack $(RAW) $@ --version $(FW_VERSION) --force

$(RAW): $(ELF)
	$(CROSS_COMPILE)objcopy -O binary $< $@

$(ELF): $(OBJECTS) $(BSP)/linker.ld Makefile
	$(CROSS_COMPILE)gcc $(CPU) -nostdlib --specs=nano.specs -T$(BSP)/linker.ld \
		-Wl,--gc-sections,--build-id=none,-z,noexecstack,-Map=$(BUILD)/k10pro-v7.map \
		$(OBJECTS) -Wl,--start-group -lm -lc -lgcc -Wl,--end-group -o $@

$(BUILD)/arm.config: FORCE
	@mkdir -p $(@D)
	@value='$(CROSS_COMPILE)gcc $(ARM_FLAGS) $(DEFINES)'; \
		if test ! -f '$@' || test "$$(cat '$@')" != "$$value"; then printf '%s\n' "$$value" > '$@'; fi

$(BUILD)/arm/%.o: %.c Makefile $(BUILD)/arm.config
	@mkdir -p $(@D)
	$(CROSS_COMPILE)gcc $(INCLUDES) $(DEFINES) $(ARM_FLAGS) $(WARN) $(FT8_WARN) -MMD -MP -c $< -o $@

# 先交给目标预处理器裁去禁用的菜单，再对本次构建的范围与英文后备标题去重。
$(BUILD)/factory_menu.inc: src/factory_items.def board/receive_board.h tools/compile_menu.py Makefile $(BUILD)/arm.config
	$(CROSS_COMPILE)gcc -E -P -x c $(INCLUDES) $(DEFINES) -imacros board/receive_board.h $< -o $@.pp
	$(PYTHON) -B tools/compile_menu.py $@.pp > $@.tmp
	mv $@.tmp $@

$(BUILD)/arm/src/factory_menu.o: $(BUILD)/factory_menu.inc
$(BUILD)/arm/src/factory_menu.o: private ARM_FLAGS += -I$(abspath $(BUILD))

# 本页的中文选项与官方 NOR 字模共用 GB2312；源文件保持 UTF-8 便于维护。
$(BUILD)/arm/src/factory_menu.o $(BUILD)/arm/src/memory_menu.o $(BUILD)/arm/src/contact_menu.o: private ARM_FLAGS += -fexec-charset=GB2312
# 在接收算法和 BK 驱动中按最终调用关系裁剪。系数与轨道数学单独编译，减少数学代码展开。
LTO_SOURCES = $(filter-out src/goertzel.c src/orbit_math.c,$(DSP)) board/bk4829.c
# 主循环和 Si4732 驱动单独编译，保留寄存器回放入口并控制链接后的体积。
LTO_SOURCES += $(filter-out $(BSP)/src/si4732.c,$(BSP_SRC)) src/channels.c src/channel_scan.c src/settings.c \
               src/memory_menu.c src/factory_menu.c src/contact_menu.c src/name_editor.c
LTO_SOURCES += board/cps_layout.c board/cps_picture.c board/checksum.c board/serial_gpio.c
LTO_SOURCES += board/receiver.c board/fm_radio.c board/signaling.c
$(patsubst %.c,$(BUILD)/arm/%.o,$(LTO_SOURCES)): private ARM_FLAGS += -flto
$(SOFTFP:%.c=$(BUILD)/arm/%.o): private ARM_FLAGS += -fno-builtin

# 这些独立编译单元在 M0+ 上保留小函数调用更短，尤其可减少面板和软浮点的文字池。
$(BUILD)/arm/src/panel.o: private ARM_FLAGS += -fno-inline-small-functions
COMPACT_CALLS = src/softfp_arithmetic.c src/orbit_math.c board/cps_usb.c board/cps_protocol.c \
                board/aprs_frame.c src/voice_tx.c board/cps_bluetooth.c
$(patsubst %.c,$(BUILD)/arm/%.o,$(COMPACT_CALLS)): private ARM_FLAGS += -fno-inline-functions-called-once

# 这些编译单元在 M0+ 上以公共分支替代重复指令，给普通 FM 搜台腾出应用空间。
BRANCH_SOURCES = board/bk4829.c src/doppler.c src/gnss.c src/settings.c \
                 third_party/ft8_lib/decode.c $(BSP)/src/si4732.c $(LOSEHU)/sgp.c
$(patsubst %.c,$(BUILD)/arm/%.o,$(BRANCH_SOURCES)): private ARM_FLAGS += -mbranch-cost=3
$(BUILD)/arm/src/factory_menu.o: private ARM_FLAGS += -fno-jump-tables -fno-inline-functions-called-once
$(BUILD)/arm/board/receiver.o $(BUILD)/arm/board/fm_radio.o: private ARM_FLAGS += -fno-jump-tables
$(BUILD)/arm/src/panel.o: private ARM_FLAGS += -fno-tree-tail-merge -fno-tree-fre
# 在 M0+ 上保留发射信令短分支的共享装载，避免重复的寄存器准备指令。
$(BUILD)/arm/board/tx_signals.o: private ARM_FLAGS += -fno-tree-fre
$(BUILD)/arm/src/settings.o: private ARM_FLAGS += -fno-tree-ter
$(BUILD)/arm/third_party/ft8_lib/message.o: private ARM_FLAGS += -fno-tree-switch-conversion
$(BUILD)/arm/board/broadcast.o: private ARM_FLAGS += -fno-reorder-blocks
$(BUILD)/arm/src/softfp_arithmetic.o $(BUILD)/arm/board/aprs_frame.o \
$(BUILD)/arm/board/cps_bluetooth.o $(BUILD)/arm/src/gnss.o: private ARM_FLAGS += -fno-tree-dominator-opts
$(BUILD)/arm/board/aprs_frame.o: private ARM_FLAGS += -mbranch-cost=1

$(BUILD)/arm/startup.o: $(BSP)/startup.S Makefile $(BUILD)/arm.config
	@mkdir -p $(@D)
	$(CROSS_COMPILE)gcc $(CPU) -g -x assembler-with-cpp -c $< -o $@

$(BUILD)/arm/src/%.o: src/%.S Makefile $(BUILD)/arm.config
	@mkdir -p $(@D)
	$(CROSS_COMPILE)gcc $(CPU) -g -x assembler-with-cpp -c $< -o $@

test: $(BUILD)/dsp-test $(BUILD)/driver-test
	$(BUILD)/dsp-test tests/ft8-1234-8k.pcm
	@set -e; for case in nor-normal nor-unknown nor-absent nor-timeout nor-fault nor-transfer-timeout nor-busy \
		si-normal si-absent si-stuck si-stretch-timeout si-cts-timeout si-command-error \
		si-wrong-part si-tune-timeout si-tune-mismatch; do $(BUILD)/driver-test $$case; done

$(BUILD)/dsp-test: tests/replay.c $(DSP) $(TEST_ENCODER) $(HEADERS) Makefile $(BUILD)/arm.config
	@mkdir -p $(@D)
	$(HOST_CC) $(INCLUDES) $(DEFINES) $(HOST_FLAGS) $(WARN) $(FT8_WARN) -std=c11 \
		tests/replay.c $(DSP) $(TEST_ENCODER) -lm -o $@

DRIVER_TEST = $(K10)/tests/test_drivers.c $(BSP)/src/si4732.c $(BSP)/src/spi_nor.c
$(BUILD)/driver-test: $(DRIVER_TEST) $(HEADERS) $(wildcard $(K10)/tests/mocks/k10/*.h) Makefile
	@mkdir -p $(@D)
	$(HOST_CC) $(HOST_FLAGS) $(WARN) -std=c11 -I$(K10)/tests/mocks -I$(BSP)/include $(DRIVER_TEST) -o $@

verify: $(ELF)
	$(PYTHON) -B tools/replay_power_switch.py "$(ELF)" --features $(ENABLED) $(if $(filter 1,$(BK1080)),BK1080)
	$(PYTHON) -B tools/replay_fp_compare.py "$(ELF)"
	$(PYTHON) -B tools/replay_decimal.py "$(ELF)"
	$(PYTHON) -B tools/replay_softfp.py "$(ELF)"
	$(PYTHON) -B tools/replay_idiv.py "$(ELF)"
	$(PYTHON) -B tools/replay_arm.py $(ELF) --records $(BUILD)/replay --features $(ENABLED) $(if $(filter 1,$(BK1080)),BK1080) --keypad $(KEYPAD)
	$(PYTHON) -B tools/replay_panel.py $(ELF) --features $(ENABLED) $(if $(filter 1,$(BK1080)),BK1080)

verify-configs:
	$(PYTHON) -B tools/verify_configs.py --make="$(MAKE)" --cross-compile="$(CROSS_COMPILE)" --keypad="$(KEYPAD)" --bk1080="$(BK1080)"

replay-stock-aircopy:
	$(PYTHON) -B tools/replay_stock_aircopy.py "$(STOCK)" $(if $(NOR),--nor "$(NOR)")

compare-stock: $(ELF)
	$(PYTHON) -B tools/compare_stock.py "$(STOCK)" "$(ELF)"
ifeq ($(BK_SPECTRUM),1)
	$(PYTHON) -B tools/replay_spectrum_bars.py "$(STOCK)" "$(ELF)" $(if $(NOR),--nor "$(NOR)" $(if $(V6_FONTS),--v6 "$(V6_FONTS)"))
endif
	$(PYTHON) -B tools/replay_backlight.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_keypad.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_rtc_menu.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_screen_timeout.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_selected_contact.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_key_beep.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_side_keys.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_battery.py "$(STOCK)" "$(ELF)" $(if $(NOR),"$(NOR)")
	$(PYTHON) -B tools/replay_voice_tx.py "$(STOCK)" "$(ELF)" $(if $(NOR),"$(NOR)")
	$(PYTHON) -B tools/replay_talk_beep.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_tx_signals.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_alarm.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_vox.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_tx_dial.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_ptt_id.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_startup_channels.py "$(STOCK)" "$(ELF)" $(if $(NOR),"$(NOR)")
	$(PYTHON) -B tools/replay_squelch.py "$(STOCK)" "$(ELF)" $(if $(NOR),"$(NOR)")
	$(PYTHON) -B tools/replay_rx_tones.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_dtmf.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_decode_response.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_watch.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_rx_saver.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_saver_accessories.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_channel_scan.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_settings.py "$(STOCK)" "$(ELF)" $(if $(NOR),"$(NOR)")
	$(PYTHON) -B tools/replay_memory.py "$(STOCK)" "$(ELF)" $(if $(NOR),"$(NOR)")
	$(PYTHON) -B tools/replay_cps_panel.py "$(ELF)"
	$(PYTHON) -B tools/replay_boot_timing.py "$(ELF)"
ifneq ($(strip $(NOR)),)
	$(PYTHON) -B tools/replay_factory_menu.py "$(STOCK)" "$(ELF)" "$(NOR)"
	$(PYTHON) -B tools/replay_factory_reset.py "$(STOCK)" "$(ELF)" "$(NOR)"
	$(PYTHON) -B tools/replay_call_channel.py "$(STOCK)" "$(ELF)" "$(NOR)"
	$(PYTHON) -B tools/replay_signal_meter.py "$(STOCK)" "$(ELF)" "$(NOR)"
	$(PYTHON) -B tools/replay_channel_views.py "$(STOCK)" "$(ELF)" "$(NOR)"
	$(PYTHON) -B tools/replay_display_stack.py "$(ELF)" "$(NOR)"
	$(PYTHON) -B tools/replay_startup_screen.py "$(STOCK)" "$(ELF)" "$(NOR)"
	$(PYTHON) -B tools/replay_bluetooth.py "$(STOCK)" "$(ELF)" "$(NOR)" $(if $(strip $(APK)),--apk "$(APK)")
	$(PYTHON) -B tools/replay_bt_accessory.py "$(STOCK)" "$(ELF)" "$(NOR)"
	$(PYTHON) -B tools/replay_cps.py --stock "$(STOCK)" --nor "$(NOR)"
	$(PYTHON) -B tools/replay_channel_fonts.py "$(ELF)" "$(NOR)" $(if $(V6_FONTS),--v6 "$(V6_FONTS)")
endif
ifeq ($(APRS),1)
	$(PYTHON) -B tools/replay_aprs_ptt.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_aprs.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_aprs_panel.py "$(ELF)"
	$(PYTHON) -B tools/replay_aprs_history.py "$(STOCK)" "$(ELF)" $(if $(NOR),--nor "$(NOR)")
	$(PYTHON) -B tools/replay_aprs_schedule.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_aprs_reply.py "$(STOCK)" "$(ELF)"
endif
ifeq ($(SI4732),1)
	$(PYTHON) -B tools/replay_broadcast.py "$(STOCK)" "$(ELF)" $(if $(NOR),"$(NOR)")
	$(PYTHON) -B tools/replay_fm_radio.py "$(STOCK)" "$(ELF)" $(if $(NOR),"$(NOR)")
	$(PYTHON) -B tools/replay_fm_priority.py "$(STOCK)" "$(ELF)"
	$(PYTHON) -B tools/replay_si4732_seek.py "$(STOCK)" "$(ELF)"
ifneq ($(strip $(NOR)),)
	$(PYTHON) -B tools/replay_radio_presets.py "$(STOCK)" "$(ELF)" "$(NOR)"
endif
endif
ifeq ($(BK1080),1)
	$(PYTHON) -B tools/replay_bk1080.py "$(STOCK)" "$(ELF)"
endif
ifeq ($(DOPPLER),1)
	$(PYTHON) -B tools/replay_gnss_fix.py "$(STOCK)" "$(ELF)"
endif
ifeq ($(WX),1)
	$(PYTHON) -B tools/replay_weather.py "$(STOCK)" "$(ELF)"
endif

-include $(OBJECTS:.o=.d)
