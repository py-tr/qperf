#!/bin/sh
# try-without-qnx.sh: the whole qperf workflow on two real recordings shipped in the repository. No QNX, no licence.
# Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
#
# Recordings: docs/evidence/ab-2026-12-15/recordings/{planted,fixed} (raw samples + kernel-trace join of the project's
# own read() demo on QNX OS 8.0 in QEMU; indicative). Without the target binaries, functions inside the demo and the
# QNX libraries show as addresses; the findings, timelines and the check are computed from the trace and are complete.
# Needs: Python 3 with pyelftools. Output: try-out/ (HTML reports you can open in a browser).
set -u
here=$(cd "$(dirname "$0")/.." && pwd)
rec="$here/docs/evidence/ab-2026-12-15/recordings"
out="$here/try-out"; mkdir -p "$out"
for build in planted fixed; do
  mkdir -p "$out/$build"
  for f in samples join; do gzip -dc "$rec/$build/$f.jsonl.gz" > "$out/$build/$f.jsonl"; done
done

echo "== 1. Report: findings in plain sentences (the planted lock mistake)"
"$here/qperf" report "$out/planted/samples.jsonl" --trace "$out/planted/join.jsonl" --view wall \
    --folded "$out/planted.folded" --html "$out/planted.html" | grep '^FINDING' | cut -c1-200
"$here/qperf" report "$out/fixed/samples.jsonl" --trace "$out/fixed/join.jsonl" --view wall \
    --folded "$out/fixed.folded" --html "$out/fixed.html" > /dev/null

echo; echo "== 2. Diff: what the two-call fix changed"
"$here/qperf" diff "$out/planted.folded" "$out/fixed.folded" -o "$out/diff.html" | head -5

echo; echo "== 3. CI gate: qperf check (planted must FAIL, fixed must PASS)"
sh "$here/check/replay-ab.sh" | grep -E '^(==|FAIL|exit status|replay-ab)'

echo; echo "== 3b. A latency budget as a CI rule: priority-30 requests, 99th percentile within 3000 us"
for build in planted fixed; do
  printf '%s: ' "$build"
  "$here/qperf" check "$out/$build" --max-behind-lower 1 --max-request-us 30=3000 | grep -c '^FAIL' | sed 's/^0$/PASS (exit 0)/; s/^[1-9].*/FAIL (exit 1)/'
done

echo; echo "== 4. A coding agent's view: qperf mcp, tool qperf_slowest"
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/call\",\"params\":{\"name\":\"qperf_slowest\",\"arguments\":{\"dir\":\"$out/planted\",\"n\":1}}}" \
  | "$here/qperf" mcp | tail -1 | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["content"][0]["text"])'

echo; echo "Open try-out/planted.html, try-out/fixed.html and try-out/diff.html in a browser."
