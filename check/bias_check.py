#!/usr/bin/env python3
"""bias_check.py - gate "bias": compare three estimates of each duty thread's on-CPU share with its own CPU time.

  trace    cycles the thread spent RUNNING in the kernel trace / trace span   (gated, see bounds.conf)
  flame graph  fraction of qps rounds in which the report counts the thread on a CPU (its RUNNING interval at the
               sample time, or qps itself took its CPU): reported, not gated
  sampler state  fraction of the thread's samples whose state, as read by qps itself, was RUNNING: reported

usage: bias_check.py serial.txt [vcpus]
Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "host"))
from qperf.elfinfo import ElfCache, SymbolPath  # noqa: E402
from qperf.profile import Report  # noqa: E402
from qperf.sample import parse_records  # noqa: E402
from qperf.symbolize import Symbolizer  # noqa: E402
from qperf.unwind import Unwinder  # noqa: E402


def bounds():
    b = {}
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bounds.conf")
    for ln in open(p, encoding="utf-8"):
        ln = ln.strip()
        if ln and not ln.startswith("#") and "=" in ln:
            k, v = ln.split("=", 1)
            b[k.strip()] = float(v)
    return b


def main(path, vcpus="?"):
    tol = bounds()["BIAS_TRACE_ABS_TOL"]
    text = open(path, encoding="utf-8", errors="replace").read()
    ok = True
    arms = re.findall(r"^BIAS-ARM (\S+) duty_pid=(\d+) target_prio=(\d+) qps_prio=(\d+) qps_rc=(\d+) trace_rc=(\d+) duty_rc=(\d+) qjoin_rc=(\d+)", text, re.M)
    if len(arms) != 2:
        print(f"BIAS GATE: FAIL (expected 2 arms, found {len(arms)}; the guest run did not finish)")
        return 1
    chunks = re.split(r"^BIAS-ARM .*$", text, flags=re.M)
    print(f"vcpus={vcpus} tolerance (trace) = +-{tol:.2f}")
    for i, (name, dpid, tprio, qprio, qrc, trc, drc, jrc) in enumerate(arms):
        dpid = int(dpid)
        truth = {int(m[0]): (int(m[1]), float(m[2])) for m in re.findall(r"^DUTY-THREAD tid=(\d+) pct=(\d+) cpu_ms=\S+ wall_ms=\S+ share=(\S+)", chunks[i], re.M)}
        def block(f):
            m = re.search(rf"^BIAS-FILE-BEGIN {name} {f}\n(.*?)^BIAS-FILE-END {name} {f}", text, re.M | re.S)
            out = []
            for ln in (m.group(1).splitlines() if m else []):
                try:
                    out.append(json.loads(ln))
                except json.JSONDecodeError:
                    pass
            return out
        samples = [r for r in block("bs.jsonl") if r.get("type") == "sample"]
        recs = block("bi.jsonl")
        oncpu = [r for r in recs if r.get("type") == "oncpu"]
        cput = {r["tid"]: r for r in recs if r.get("type") == "cputime" and r["pid"] == dpid}
        rcs_ok = all(int(x) == 0 for x in (qrc, trc, drc, jrc))
        print(f"== arm {name}: target prio {tprio}, qps prio {qprio}; rc qps/trace/duty/qjoin = {qrc}/{trc}/{drc}/{jrc}; "
              f"rounds in trace {len(oncpu)}; samples {len(samples)}")
        ok &= rcs_ok and len(oncpu) > 100
        if len(truth) != 2:   # the arm runs `duty ... 20,50`: two threads must have been compared
            print(f"   expected 2 DUTY-THREAD lines, found {len(truth)} -> FAIL")
            ok = False
        # what the flame graph counts as on-CPU (the report's own rule), per round; reported, not gated
        prof = parse_records([json.dumps(r) for r in block("bs.jsonl")])
        cache = ElfCache(SymbolPath([], []))
        rep = Report(prof, recs, Unwinder(cache), Symbolizer(cache))
        rounds = len({s.round for s in prof.samples}) or 1
        for tid, (pct, share) in sorted(truth.items()):
            ct = cput.get(tid)
            tr = ct["cycles"] / ct["span"] if ct and ct["span"] else 0.0
            fg = sum(1 for s in prof.samples if s.tid == tid and rep.on_cpu(s)) / rounds
            mine = [s for s in samples if s["tid"] == tid]
            naive = sum(1 for s in mine if s["state"] == "RUNNING") / len(mine) if mine else 0.0
            t_ok = abs(tr - share) <= tol
            ok &= t_ok
            print(f"   tid {tid} duty {pct:3d} %: own CPU-time share {share:.3f} | trace {tr:.3f} ({'PASS' if t_ok else 'FAIL'}) | "
                  f"flame-graph samples {fg:.3f} | sampler's own state {naive:.3f} (n={len(mine)})")
    print("BIAS GATE:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "?"))
