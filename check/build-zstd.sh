#!/bin/bash
# build-zstd.sh - fetch zstd (third-party open-source software, BSD licence) from its upstream release, check the
# published SHA-256, and cross-compile it unmodified for QNX 8.0 (-O2, no frame pointers) for the `QPERF_DEMO=zstd`
# recording (`check.sh record`). Nothing from zstd is stored in this repository.
#   usage: source ~/qnx800/qnxsdp-env.sh; check/build-zstd.sh        (QPERF_ARCH=aarch64le for aarch64)
# Output: $QPERF_WORK/oss/{zstd,zstd.strip,datagen}
# Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
set -euo pipefail
V=1.6.0
SHA=2ba599ae2a257976278e7e71e998433a387bfd18aa7b78678229fd5d84f5e9b8
URL=https://github.com/meta/zstd/releases/download/v$V/zstd-$V.tar.gz
W=${QPERF_WORK:-$HOME/qperf-work}
ARCH=${QPERF_ARCH:-x86_64}
case $ARCH in x86_64) QCCV=gcc_ntox86_64; STRIP=ntox86_64-strip ;; aarch64le) QCCV=gcc_ntoaarch64le; STRIP=ntoaarch64-strip ;;
  *) echo "unknown QPERF_ARCH $ARCH"; exit 2 ;; esac
[ "$ARCH" = x86_64 ] || W="$W-$ARCH"
command -v qcc > /dev/null || { echo "source qnxsdp-env.sh first"; exit 2; }
DL="$W/oss-dl"; SRC="$W/oss-src"; OUT="$W/oss"
mkdir -p "$DL" "$OUT"
# download under a temporary name, so an interrupted download never looks like a finished one
[ -f "$DL/zstd-$V.tar.gz" ] || { curl -sSLf -o "$DL/zstd-$V.tar.gz.part" "$URL" && mv "$DL/zstd-$V.tar.gz.part" "$DL/zstd-$V.tar.gz"; }
echo "$SHA  $DL/zstd-$V.tar.gz" | sha256sum -c - || { rm -f "$DL/zstd-$V.tar.gz"; echo "damaged download deleted; run again"; exit 1; }
rm -rf "$SRC"; mkdir -p "$SRC"; tar xzf "$DL/zstd-$V.tar.gz" -C "$SRC"
Z="$SRC/zstd-$V"; cd "$Z"
CC=(qcc "-V$QCCV" -O2 -g -fomit-frame-pointer "-fdebug-prefix-map=$Z=/zstd")   # an array: paths with spaces work
# the zstd command line tool, multi-threaded (-T), C code only (no assembly), no legacy formats
"${CC[@]}" -DZSTD_MULTITHREAD -DZSTD_DISABLE_ASM -DZSTD_LEGACY_SUPPORT=0 -DBACKTRACE_ENABLE=0 -Ilib -Ilib/common \
    lib/common/*.c lib/compress/*.c lib/decompress/*.c lib/dictBuilder/*.c programs/*.c -o "$OUT/zstd"
$STRIP -o "$OUT/zstd.strip" "$OUT/zstd"
# zstd's own test-data generator, for an input file that is the same on every run
"${CC[@]}" -Ilib -Ilib/common -Iprograms tests/datagencli.c tests/loremOut.c programs/datagen.c programs/util.c \
    programs/timefn.c programs/lorem.c lib/common/*.c -o "$OUT/datagen"
ls -la "$OUT"
