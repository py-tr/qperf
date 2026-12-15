#!/bin/sh
# replay-ab.sh: re-run the A/B CI gate on two real recordings shipped in the repository. No QNX needed.
# Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
#
# The recordings (docs/evidence/ab-2026-12-15/recordings/) are the raw samples and kernel-trace join of two fresh
# recordings of the project's own read() demo on QNX OS 8.0 in QEMU: "planted" with the lock mistake
# (QD_HOLD_LOCK=1), "fixed" without it. qperf check must FAIL (exit 1) on the first and PASS (exit 0) on the second.
# Needs: Python 3 with pyelftools.
set -u
here=$(cd "$(dirname "$0")/.." && pwd)
rec="$here/docs/evidence/ab-2026-12-15/recordings"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
rc_all=0
for build in planted fixed; do
  mkdir -p "$tmp/$build"
  for f in samples join; do gzip -dc "$rec/$build/$f.jsonl.gz" > "$tmp/$build/$f.jsonl"; done
  echo "== $build build: ./qperf check --max-lock-share 0.2"
  "$here/qperf" check "$tmp/$build" --max-lock-share 0.2 --junit "$tmp/$build.xml"
  rc=$?
  echo "exit status $rc"
  if [ "$build" = planted ] && [ $rc -ne 1 ]; then echo "UNEXPECTED: the planted build should fail"; rc_all=1; fi
  if [ "$build" = fixed ] && [ $rc -ne 0 ]; then echo "UNEXPECTED: the fixed build should pass"; rc_all=1; fi
done
[ $rc_all -eq 0 ] && echo "replay-ab: as expected (planted FAIL, fixed PASS)"
exit $rc_all
