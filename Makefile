# Builds the target programs for QNX 8.0 into build/<arch>/ (needs the SDP environment: source qnxsdp-env.sh).
#   make                 x86_64 (default)
#   make ARCH=aarch64le  aarch64
# Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
ARCH   ?= x86_64
CC      = qcc -Vgcc_nto$(ARCH)
CFLAGS  = -O2 -g "-fdebug-prefix-map=$(CURDIR)=/qperf" -Wall -Wextra -Wno-unused-parameter
BUILD   = build/$(ARCH)
TARGETS = $(BUILD)/qps $(BUILD)/qjoin $(BUILD)/qd_client $(BUILD)/qd_gateway $(BUILD)/qd_worker \
          $(BUILD)/qd_sensor $(BUILD)/qd_reader

all: $(TARGETS)

$(BUILD):
	mkdir -p $@
$(BUILD)/qps: target/qps.c | $(BUILD)
	$(CC) $(CFLAGS) -o $@ $<
$(BUILD)/qjoin: target/qjoin.c | $(BUILD)
	$(CC) $(CFLAGS) -o $@ $< -ltraceparser
$(BUILD)/qd_%: demo/qd_%.c demo/qd_common.h | $(BUILD)
	$(CC) $(CFLAGS) -Idemo -o $@ $<

clean:
	rm -rf $(BUILD)

.PHONY: all clean
