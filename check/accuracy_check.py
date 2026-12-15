#!/usr/bin/env python3
"""accuracy_check.py - gate "accuracy": unwind every chains.c sample on the host and compare it with the chain the
thread is known to run. The target ran a stripped binary; the host unwinds with the unstripped build (same build-id).

usage: accuracy_check.py serial.txt SYSROOT[:SYSROOT...] STALE_SYSROOT
Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "host"))
from qperf.elfinfo import ElfCache, SymbolPath  # noqa: E402
from qperf.sample import parse_records  # noqa: E402
from qperf.symbolize import Symbolizer  # noqa: E402
from qperf.unwind import Unwinder  # noqa: E402

EXECUTING = {"STOPPED", "READY", "RUNNING"}   # held while executing code (not blocked in a kernel call)


def _bound(key, default):
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bounds.conf")
    for ln in open(p, encoding="utf-8"):
        if ln.startswith(key + "="):
            return int(float(ln.split("=", 1)[1]))
    return default


HANDLER_MIN = _bound("ACCURACY_HANDLER_MIN_SAMPLES", 100)
CHAIN_MIN = _bound("ACCURACY_CHAIN_MIN_SAMPLES", 100)   # chains a, r, c (added 2026-12-11)
CHAINS = {
    "a": ["thread_a", "a1", "a2", "a3", "a4", "spin"],
    "c": ["thread_c", "cb_outer", "cb_inner", "cb_leaf", "spin"],
}


def is_prefix(names, chain):
    return 1 <= len(names) <= len(chain) and names == chain[:len(names)]


def check_r(n):
    if not n or n[0] != "thread_r":
        return False
    i = 1
    while i < len(n) and n[i] == "rec":
        i += 1
    depth = i - 1
    rest = n[i:]
    if rest:   # the leaf is reached only through rec(40) .. rec(0): exactly 41 rec frames, no fewer
        return depth == 41 and rest in (["rec_leaf"], ["rec_leaf", "spin"])
    return 1 <= depth <= 41


def check_s(n):
    """('ok'|'bad', in_handler)"""
    if any(x in n for x in ("sig_handler", "sig_work", "__signalstub")):
        # signal delivery: interrupted code (thread_s, sig_loop, maybe spin) ; __signalstub ; [sig_handler [; sig_work]]
        if "__signalstub" not in n:
            return "bad", True
        h = n.index("__signalstub")
        below, above = n[:h], n[h + 1:]
        if above not in ([], ["sig_handler"], ["sig_handler", "sig_work"]):
            return "bad", True
        return ("ok" if below in (["thread_s", "sig_loop"], ["thread_s", "sig_loop", "spin"]) else "bad"), True
    return ("ok" if is_prefix(n, ["thread_s", "sig_loop", "spin"]) else "bad"), False


def unwind_all(prof, roots, threads):
    cache = ElfCache(SymbolPath(roots, []))
    for maps in prof.maps.values():
        for m in maps:
            cache.expect(m.path, m.build_id)
    unw, sym = Unwinder(cache, prof.arch), Symbolizer(cache)
    out = []
    for s in prof.samples:
        if s.tid not in threads or s.held_state not in EXECUTING:
            continue
        st = unw.unwind(s, prof.maps.get(s.pid, []))
        names = [sym.name(f) for f in reversed(st.frames)]
        out.append((s, st.stop, names))
    return out, cache


def main(path, roots, stale_root):
    text = open(path, encoding="utf-8", errors="replace").read()
    m = re.search(r"^ACC-RUN pid=(\d+) qps_rc=(\d+) chains_rc=(\d+)", text, re.M)
    if not m:
        print("ACCURACY GATE: FAIL (no ACC-RUN line; the guest run did not finish)")
        return 1
    qrc, crc = int(m.group(2)), int(m.group(3))
    threads = {int(t): c for t, c in re.findall(r"^CHAINS-THREAD tid=(\d+) chain=(\w)", text, re.M)}
    body = re.search(r"^ACC-FILE-BEGIN\n(.*?)^ACC-FILE-END", text, re.M | re.S)
    prof = parse_records((body.group(1) if body else "").splitlines())
    res, cache = unwind_all(prof, roots.split(":"), threads)
    ok_all = qrc == 0 and crc == 0 and bool(res)
    per = {c: Counter() for c in "arcs"}
    bad_examples = []
    for s, stop, names in res:
        c = threads[s.tid]
        n = names[1:] if names and names[0] == "__thread_entry" else ["<no __thread_entry>"] + names
        if c in CHAINS:
            good = is_prefix(n, CHAINS[c])
            key = "ok" if good and stop == "end-of-stack" else "bad"
        elif c == "r":
            key = "ok" if check_r(n) and stop == "end-of-stack" else "bad"
        else:
            v, inh = check_s(n)
            key = ("handler-" if inh else "") + ("ok" if v == "ok" and stop == "end-of-stack" else "bad")
        per[c][key] += 1
        if key.endswith("bad") and len(bad_examples) < 8:
            bad_examples.append(f"{c} tid {s.tid} stop={stop}: {';'.join(names)}")
    print(f"rc qps={qrc} chains={crc}; samples checked {len(res)} (held while executing); build-id mismatches: {len(cache.mismatched)}")
    names_ = {"a": "a1..a4", "r": "recursion 40", "c": "function pointer", "s": "signal thread"}
    arch = prof.meta.get("arch", "x86_64")
    signal_gated = arch == "x86_64"      # aarch64: signal-handler unwinding not implemented (bounds.conf, LIMITS.md)
    print(f"target arch: {arch}" + ("" if signal_gated else " (signal-thread arm reported, not gated)"))
    for c in "arcs":
        d = per[c]
        n, ok = d["ok"] + d["bad"], d["ok"]
        gate = n > 0 and ok == n and (c == "s" or n >= CHAIN_MIN)
        extra = ""
        if c == "s":
            hn, hok = d["handler-ok"] + d["handler-bad"], d["handler-ok"]
            hgate = hn >= HANDLER_MIN and hok == hn        # gated since 2026-12-04 (bounds.conf)
            if signal_gated:
                ok_all &= gate and hgate
                extra = f"; inside the signal handler: {hok}/{hn} correct (gate: N/N, >= {HANDLER_MIN}) -> {'PASS' if hgate else 'FAIL'}"
            else:
                print(f"  chain s ({names_[c]}): {ok}/{n} correct outside the handler, {hok}/{hn} inside -> reported (not gated on {arch})")
                continue
        else:
            ok_all &= gate
        print(f"  chain {c} ({names_[c]}): {ok}/{n} correct -> {'PASS' if gate else 'FAIL'}{extra}")
    for e in (bad_examples if signal_gated else [x for x in bad_examples if not x.startswith("s ")]):
        print("    wrong:", e[:300])
    # stale arm: a different build of chains on the host must be refused, never mis-named
    sres, scache = unwind_all(prof, [stale_root] + roots.split(":")[1:], threads)
    named = sum(1 for _, _, names in sres for x in names if x in {"a1", "a2", "a3", "a4", "rec", "rec_leaf", "cb_outer",
                                                                   "cb_inner", "cb_leaf", "sig_loop", "sig_handler", "sig_work", "spin"})
    refused = any(k.endswith("/chains") for k in scache.mismatched)
    stale_ok = refused and named == 0
    ok_all &= stale_ok
    print(f"  stale host binary: refused={refused}, chain frames named from it={named} -> {'PASS' if stale_ok else 'FAIL'}")
    print("ACCURACY GATE:", "PASS" if ok_all else "FAIL")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3]))
