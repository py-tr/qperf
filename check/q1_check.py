#!/usr/bin/env python3
"""q1_check.py - read a q1 guest serial log, print each case's verdict, and check the JSON Lines written by qps.

usage: q1_check.py serial.txt     exit 0 only if every case passed and the output format is valid
Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""
import base64
import json
import re
import sys

EXPECTED = ["C1-long-hold", "C2-target-exit", "C3-target-kill", "C4-qps-sigterm", "C5-qps-sigkill-release",
            "C6-refusals", "C7-stop-warning", "C8-output-file"]


def check_jsonl(lines):
    """Returns (ok, message)."""
    kinds = {}
    samples = 0
    for n, line in enumerate(lines, 1):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as e:
            return False, f"line {n}: bad JSON: {e}"
        k = rec.get("type")
        kinds[k] = kinds.get(k, 0) + 1
        if n == 1 and k != "meta":
            return False, "first record is not meta"
        if k == "sample":
            samples += 1
            for f in ("round", "t_ns", "cc", "pid", "tid", "state", "held_state", "regs", "stack"):
                if f not in rec:
                    return False, f"line {n}: sample without {f}"
            for r in ("ip", "sp", "fp"):
                int(rec["regs"][r], 16)
            raw = base64.b64decode(rec["stack"]["b64"])
            if len(raw) > 512:
                return False, f"line {n}: stack copy longer than -s 512"
        if k == "maps" and not rec.get("maps"):
            return False, f"line {n}: maps record without executable mappings"
        if k == "maps":
            ids = [m.get("build_id", "") for m in rec["maps"] if m["path"].endswith("/busy")]
            if not ids or not all(re.fullmatch(r"[0-9a-f]{16,64}", i or "") for i in ids):
                return False, f"line {n}: no build-id read from target memory for the busy binary: {ids}"
    if kinds.get("meta") != 1 or not kinds.get("maps") or samples == 0:
        return False, f"record counts wrong: {kinds}"
    return True, f"records {kinds}"


def main(path):
    text = open(path, encoding="utf-8", errors="replace").read()
    seen = {}
    for m in re.finditer(r"^Q1-CASE (\S+) (PASS|FAIL) ?(.*)$", text, re.M):
        seen[m.group(1)] = (m.group(2), m.group(3))
    ok = True
    for c in EXPECTED:
        v, d = seen.get(c, ("MISSING", ""))
        print(f"{c:26s} {v:7s} {d}")
        ok &= v == "PASS"
    m = re.search(r"^Q1-JSONL-BEGIN\n(.*?)^Q1-JSONL-END", text, re.M | re.S)
    if m:
        fok, msg = check_jsonl([ln for ln in m.group(1).splitlines() if ln.strip()])
    else:
        fok, msg = False, "no JSONL block in the log"
    print(f"{'C8-format (host)':26s} {'PASS' if fok else 'FAIL':7s} {msg}")
    ok &= fok
    print("Q1 GATE:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
