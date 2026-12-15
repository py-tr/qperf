#!/usr/bin/env python3
"""join_check.py - gate "join": compare qperf's exact join with the servers' own logs.

Input: the serial log of guest-join.sh, which holds qps samples (s.jsonl), qjoin ipc records (ipc.jsonl) and the
ground-truth logs of qd_gateway and qd_worker (GT lines, see demo/qd_common.h).

For every sample of a thread that is REPLY-blocked on qd_gateway (hop 1: client -> gateway) or on qd_worker
(hop 2: gateway -> worker), the server thread chosen by the join (trace) must equal the server thread named by the
server's own log for the message being served at that instant. PASS: >= 99 % on both hops, with at least 100
samples per hop.

usage: join_check.py serial.txt
Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "host"))
from qperf.join import IpcIndex, Ipc, join_sample  # noqa: E402
from qperf.profile import ServerIndex  # noqa: E402

TOL_US = 10.0


def bounds():
    b = {}
    for ln in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "bounds.conf"), encoding="utf-8"):
        ln = ln.strip()
        if ln and not ln.startswith("#") and "=" in ln:
            k, v = ln.split("=", 1)
            b[k.strip()] = float(v)
    return b


B = bounds()
MIN_SAMPLES = int(B["JOIN_MIN_SAMPLES"])
THRESHOLD = B["JOIN_MIN_FRACTION"]
REPORT_THRESHOLD = B["JOIN_REPORT_MIN_FRACTION"]
START_WINDOW_MS = B.get("JOIN_TRACE_START_WINDOW_MS", 0.0)


def files(text):
    out = {}
    for m in re.finditer(r"^JOIN-FILE-BEGIN (\S+)\n(.*?)^JOIN-FILE-END \1", text, re.M | re.S):
        out[m.group(1)] = [ln for ln in m.group(2).splitlines() if ln.strip()]
    return out


def jsonl(lines):
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            pass   # a line cut by the serial console; counted below
    return out


def gt_index(lines):
    recs = []
    for ln in lines:
        f = ln.split()
        if len(f) != 11 or f[0] != "GT":
            continue
        spid, stid, rcvid, cpid, ctid = (int(x) for x in f[1:6])
        t0, t1 = int(f[9]), int(f[10])
        recs.append(Ipc(cpid, ctid, spid, stid, t0, t1 if t1 else None, int(f[6]), int(f[7]), -1, int(f[8]), rcvid))
    return IpcIndex(recs), recs


def main(path):
    text = open(path, encoding="utf-8", errors="replace").read()
    m = re.search(r"^JOIN-PIDS client=(\d+) gateway=(\d+) worker=(\d+) qps_rc=(\d+) client_rc=(\d+) qjoin_rc=(\d+)", text, re.M)
    if not m:
        print("JOIN GATE: FAIL (no JOIN-PIDS line; the guest run did not finish)")
        return 1
    cp, gp, wp, qrc, crc, jrc = (int(x) for x in m.groups())
    fl = files(text)
    samples = jsonl(fl.get("s.jsonl", []))
    ipc_recs = jsonl(fl.get("ipc.jsonl", []))
    meta = next((r for r in samples if r.get("type") == "meta"), {})
    cps = meta.get("cycles_per_sec") or 0
    summ = next((r for r in ipc_recs if r.get("type") == "qjoin_summary"), {})
    tidx = IpcIndex.from_records(ipc_recs)
    gidx, gt = gt_index(fl.get("gtg.txt", []) + fl.get("gtw.txt", []))
    tol = int(cps * TOL_US / 1e6) if cps else 40000
    print(f"pids client={cp} gateway={gp} worker={wp}; rc qps={qrc} client={crc} qjoin={jrc}; cycles/s={cps}; tol={tol} cycles")
    print(f"qjoin: {json.dumps(summ)}")
    print(f"records: samples={sum(1 for r in samples if r.get('type') == 'sample')} ipc={sum(1 for r in ipc_recs if r.get('type') == 'ipc')} "
          f"gt={len(gt)} (lines in file: s={len(fl.get('s.jsonl', []))} ipc={len(fl.get('ipc.jsonl', []))})")

    # (a) every ground-truth message whose receive lies inside the trace must be in the trace with the same server thread
    tr = [r for r in ipc_recs if r.get("type") == "ipc"]
    a_ok = True
    if tr:
        lo, hi = min(r["t_rcv"] for r in tr), max(r["t_rcv"] for r in tr)
        inwin = [g for g in gt if lo <= g.t_rcv <= hi]
        # Match each logged message to the trace record that CONTAINS it: same client thread, server process and
        # rcvid, kernel receive at or before the logged receive time, kernel reply at or after the logged reply
        # time (the log's times are taken inside the server, between the two kernel calls). One client thread's
        # messages never overlap, so containment identifies the message exactly, however late the log was taken.
        byk = {}
        for r in tr:
            byk.setdefault((r["client_pid"], r["client_tid"], r["server_pid"], r["rcvid"]), []).append(r)
        # messages already being served when the trace started: qjoin saw only their reply
        early = [r for r in ipc_recs if r.get("type") == "reply_without_receive"]
        first_rcv = {}   # per client thread and server: the earliest receive in the trace
        for r in tr:
            k = (r["client_pid"], r["client_tid"], r["server_pid"])
            first_rcv[k] = min(first_rcv.get(k, r["t_rcv"]), r["t_rcv"])
        start_win = (cps or 4e9) * START_WINDOW_MS / 1000
        def reply_only(g):
            return any(r["server_pid"] == g.server_pid and r["rcvid"] == g.rcvid and g.t_rep is not None
                       and r["t_rep"] >= g.t_rep and r["t_rep"] - g.t_rep < (cps or 4e9) * 0.05 for r in early)
        def started_before_trace(g):
            # a client thread's FIRST message can have been received before the trace started
            return first_rcv.get((g.client_pid, g.client_tid, g.server_pid), float("inf")) >= g.t_rcv and reply_only(g)
        def containing(g):
            return [r for r in byk.get((g.client_pid, g.client_tid, g.server_pid, g.rcvid), [])
                    if r["t_rcv"] <= g.t_rcv and (r["t_rep"] is None or g.t_rep is None or r["t_rep"] >= g.t_rep)]
        def in_trace_startup(g):
            # the trace starts per CPU: in its first START_WINDOW_MS a receive on a CPU whose trace had not begun
            # yet is missing although the same client's earlier message (on another CPU) is in the trace
            return (not started_before_trace(g) and g.t_rcv - lo < start_win and not containing(g)
                    and reply_only(g))
        n_before = sum(1 for g in inwin if started_before_trace(g))
        n_start = sum(1 for g in inwin if in_trace_startup(g))
        inwin = [g for g in inwin if not started_before_trace(g) and not in_trace_startup(g)]
        found = same = 0
        gaps = []
        for g in inwin:
            c = containing(g)
            if len(c) != 1:
                continue
            best = c[0]
            found += 1
            gaps.append(g.t_rcv - best["t_rcv"])
            same += best["server_tid"] == g.server_tid
        gaps.sort()
        gtxt = (f"; log time minus trace time: median {gaps[len(gaps) // 2] * 1e6 / cps:.1f} us, "
                f"max {gaps[-1] * 1e6 / cps:.1f} us, min {gaps[0] * 1e6 / cps:.1f} us") if gaps and cps else ""
        print(f"(a) ground-truth messages inside the trace: {len(inwin)} (plus {n_before} already being served when the trace "
              f"started, and {n_start} received in the trace's first {START_WINDOW_MS:g} ms on a CPU whose trace had not "
              f"begun: only their reply is in the trace); found in trace: {found}; same server thread: {same}{gtxt}")
        clients = {(g.client_pid, g.client_tid, g.server_pid) for g in gt}
        a_ok = (len(inwin) > 0 and found == len(inwin) and same == found and n_before <= len(clients)
                and n_start <= len(clients))
    else:
        print("(a) no ipc records")
        a_ok = False

    # (b) sample join, per hop
    nm = re.search(r"^JOIN-NAMES (\S+) (\S+) (\S+)", text, re.M)
    n1, n2, n3 = nm.groups() if nm else ("client", "gateway", "worker")
    hops = {gp: f"hop1 {n1}->{n2}", wp: f"hop2 {n2}->{n3}"}
    res = {h: {"n": 0, "correct": 0, "wrong": 0, "unjoined": 0, "no_gt": 0, "via_msg": 0} for h in hops}
    send_blocked = {h: 0 for h in hops}
    gt_by_msg = {}
    for x in gt:
        gt_by_msg.setdefault((x.client_pid, x.client_tid, x.server_pid, x.rcvid), []).append(x)
    for s in samples:
        if s.get("type") != "sample":
            continue
        b = s.get("blocked", {}).get("pid")
        if b not in hops:
            continue
        if s.get("held_state") == "SEND":
            send_blocked[b] += 1
        st, r = join_sample(s, tidx, tol)
        if st == "not_reply":
            continue
        gst, g = join_sample(s, gidx, tol)
        if gst != "joined" and st == "joined":
            # The sample falls outside the server's logged window (e.g. before the handler started: time in the
            # resource-manager framework). Verify it through its message instead: the log entry contained in the
            # message the trace joined it to names the thread that handled that message.
            c = [x for x in gt_by_msg.get((r.client_pid, r.client_tid, r.server_pid, r.rcvid), [])
                 if x.t_rcv >= r.t_rcv and (r.t_rep is None or x.t_rep is None or x.t_rep <= r.t_rep)]
            if len(c) == 1:
                g, gst = c[0], "joined"
                res[b]["via_msg"] += 1
        if gst != "joined":
            res[b]["no_gt"] += 1      # the server's log cannot say: not counted
            continue
        res[b]["n"] += 1
        if st != "joined":
            res[b]["unjoined"] += 1
        elif r.server_tid == g.server_tid:
            res[b]["correct"] += 1
        else:
            res[b]["wrong"] += 1
    # (c) the join the REPORT uses (ServerIndex.serving): every sample of a server thread taken while that thread's
    # own log says it served a message must be attributed to that message's client thread
    sidx = ServerIndex([r for v in tidx.by_client.values() for r in v])
    gt_by_server = {}
    for x in gt:
        gt_by_server.setdefault((x.server_pid, x.server_tid), []).append(x)
    rep_res = {h: {"n": 0, "ok": 0} for h in hops}
    for s in samples:
        if s.get("type") != "sample" or s.get("pid") not in hops:
            continue
        t = s.get("cc_read") or s.get("cc")
        g = [x for x in gt_by_server.get((s["pid"], s["tid"]), []) if x.t_rep is not None and x.t_rcv <= t <= x.t_rep]
        if len(g) != 1:
            continue   # the server's log does not cover this instant
        rep_res[s["pid"]]["n"] += 1
        r = sidx.serving(s["pid"], s["tid"], t)
        rep_res[s["pid"]]["ok"] += r is not None and (r.client_pid, r.client_tid) == (g[0].client_pid, g[0].client_tid)
    c_ok = True
    for h, name in hops.items():
        d = rep_res[h]
        frac = d["ok"] / d["n"] if d["n"] else 0.0
        h_ok = d["n"] >= MIN_SAMPLES and frac >= REPORT_THRESHOLD
        c_ok &= h_ok
        print(f"(c) {name}: server-thread samples inside a logged message {d['n']}, attributed by the report's join to the "
              f"logged client thread {d['ok']} ({100 * frac:.2f} %) -> {'PASS' if h_ok else 'FAIL'}")

    ok = a_ok and c_ok and qrc == 0 and jrc == 0 and summ.get("dropped_buffers", 1) == 0
    for h, name in hops.items():
        d = res[h]
        frac = d["correct"] / d["n"] if d["n"] else 0.0
        hop_ok = d["n"] >= MIN_SAMPLES and frac >= THRESHOLD
        ok &= hop_ok
        print(f"(b) {name}: REPLY-blocked samples {d['n']}, joined to the right server thread {d['correct']} ({100 * frac:.2f} %; checked through their message's log entry: {d['via_msg']}), "
              f"wrong {d['wrong']}, not joined {d['unjoined']}; "
              f"without any log entry (not counted) {d['no_gt']}; "
              f"SEND-blocked (queued, not joined by design) {send_blocked[h]} -> {'PASS' if hop_ok else 'FAIL'}")
    print("JOIN GATE:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
