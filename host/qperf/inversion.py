"""Urgent requests waiting behind lower-priority work, per request, from the kernel trace.

For every message a server thread received, the trace gives the time it waited for a lock (MUTEX and the other lock
states, between its RUNNING intervals). For each such wait, qperf looks at the server's other threads at that
moment: a thread that holds an open request and is not itself waiting for a lock is a candidate holder. qperf records
no mutex address or owner, so the holder is inferred, and only when there is exactly one candidate. When that holder
serves a request of a lower priority than the waiting request, the wait is counted: a request waited for a lock while
the same server worked on a lower-priority request. With priority inheritance working (QNX mutexes and messages), such
a wait is bounded but can still be long, e.g. when the lock is held across a call to another server. The holder's priority during its request (the
highest the trace saw) shows whether it was raised; its own outgoing message at that moment shows where the chain
continues.

Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field

from .join import Ipc
from .profile import LOCK_STATES, STATE_NAMES, Report


@dataclass
class Wait:
    waiter: Ipc                 # the request whose server thread waited for a lock
    t0: int
    t1: int
    holders: list[Ipc]          # candidate holders (other threads of the server with an open request, not waiting)
    next_hop: Ipc | None = None  # the single holder's own message at that moment, if any


@dataclass
class Level:
    """One server and one request priority that has lower-priority requests to the same server."""
    server: int
    comm: str
    prio: int
    requests: int = 0           # requests at this priority
    time: int = 0               # their total receive-to-reply time (cycles)
    lock_wait: int = 0          # their time waiting for a lock (cycles)
    inv_requests: int = 0       # requests with at least one inversion wait
    inv_time: int = 0           # time of those waits (cycles)
    raised: int = 0             # inversion waits whose holder reached at least this priority during its request
    waits: int = 0              # all lock waits of these requests
    unknown: int = 0            # no candidate holder
    ambiguous: int = 0          # more than one candidate holder
    holder_prios: dict = field(default_factory=dict)   # lower priority -> number of inversion waits
    example: Wait | None = None


def _state_at(rep: Report, key: tuple[int, int], t: int) -> str | None:
    rr = rep.runs.get(key)
    if rr:
        i = bisect.bisect_right(rep.run_t0[key], t) - 1
        if i >= 0:
            x = rr[i]
            if x["t0"] <= t < x["t1"]:
                return "RUNNING"
            parts = rep.gap_states(key, x["t1"], t + 1, x["left"])
            if parts:
                return STATE_NAMES.get(parts[-1][2], str(parts[-1][2]))
    ts = rep.state_t.get(key)
    if ts:
        j = bisect.bisect_right(ts, t) - 1
        if j >= 0:
            s = rep.states[key][j][1]
            return STATE_NAMES.get(s, str(s))
    return None


def _lock_gaps(rep: Report, key: tuple[int, int], lo: int, hi: int) -> list[tuple[int, int]]:
    """Pieces of [lo, hi) in which this thread waited for a lock (from RUNNING intervals and state events)."""
    rr = rep.runs.get(key)
    if not rr:
        return []
    out, t0s = [], rep.run_t0[key]
    i = max(0, bisect.bisect_right(t0s, lo) - 1)
    prev = None
    while i < len(rr) and rr[i]["t0"] < hi:
        x = rr[i]
        if prev is not None:
            glo, ghi = max(prev["t1"], lo), min(x["t0"], hi)
            out += [(a, b) for a, b, s in rep.gap_states(key, glo, ghi, prev["left"])
                    if STATE_NAMES.get(s, "") in LOCK_STATES and b > a]
        prev = x
        i += 1
    if prev is not None and prev["t1"] < hi:
        out += [(a, b) for a, b, s in rep.gap_states(key, max(prev["t1"], lo), hi, prev["left"])
                if STATE_NAMES.get(s, "") in LOCK_STATES and b > a]
    return out


def _outgoing(rep: Report, pid: int, tid: int, t: int) -> Ipc | None:
    """The message a thread had sent and was waiting on at time t (it is the client), if any."""
    for (cp, ct, _sp), v in rep.client_idx.by_client.items():
        if cp != pid or ct != tid:
            continue
        i = bisect.bisect_right(rep.client_idx.keys[(cp, ct, _sp)], t) - 1
        if i >= 0 and (v[i].t_rep is None or v[i].t_rep >= t):
            return v[i]
    return None


def ledger(rep: Report) -> dict[tuple[int, int], Level]:
    """Per (server pid, request priority): lock waits of those requests and how many were inversions."""
    by_srv: dict[int, list[Ipc]] = {}
    for v in rep.client_idx.by_client.values():
        for r in v:
            if r.t_rep is not None and r.msg_prio >= 0:
                by_srv.setdefault(r.server_pid, []).append(r)
    threads: dict[int, list[int]] = {}
    for (sp, st) in rep.server_idx.by_server:
        threads.setdefault(sp, []).append(st)
    out: dict[tuple[int, int], Level] = {}
    for sp, reqs in by_srv.items():
        lowest = min(r.msg_prio for r in reqs)
        for r in reqs:
            if r.msg_prio <= lowest:
                continue
            lv = out.setdefault((sp, r.msg_prio), Level(sp, rep._comm(sp), r.msg_prio))
            lv.requests += 1
            lv.time += r.t_rep - r.t_rcv
            inv = False
            for a, b in _lock_gaps(rep, (sp, r.server_tid), r.t_rcv, r.t_rep):
                lv.waits += 1
                lv.lock_wait += b - a
                m = (a + b) // 2
                hs = []
                for tid in threads.get(sp, []):
                    if tid == r.server_tid:
                        continue
                    h = rep.server_idx.serving(sp, tid, m)
                    if h is not None and _state_at(rep, (sp, tid), m) not in LOCK_STATES:
                        hs.append(h)
                if not hs:
                    lv.unknown += 1
                    continue
                if len(hs) > 1:
                    lv.ambiguous += 1
                    continue
                h = hs[0]
                if 0 <= h.msg_prio < r.msg_prio:
                    inv = True
                    lv.inv_time += b - a
                    lv.holder_prios[h.msg_prio] = lv.holder_prios.get(h.msg_prio, 0) + 1
                    if h.server_prio_max >= r.msg_prio:
                        lv.raised += 1
                    if lv.example is None or (b - a) > (lv.example.t1 - lv.example.t0):
                        lv.example = Wait(r, a, b, hs, _outgoing(rep, sp, h.server_tid, m))
            lv.inv_requests += inv
    return {k: v for k, v in out.items() if v.waits}


def inv_waits(lv: Level) -> int:
    return sum(lv.holder_prios.values())


def describe(rep: Report, lv: Level) -> str:
    """One plain sentence for the findings list."""
    n = inv_waits(lv)
    lows = ", ".join(str(p) for p in sorted(lv.holder_prios))
    txt = (f"Priority-{lv.prio} requests to {lv.comm} ({lv.server}): {lv.inv_requests} of {lv.requests} waited for a "
           f"lock while exactly one other {lv.comm} thread was serving a lower-priority request (priority {lows}); "
           f"that is {100 * lv.inv_time / lv.time:.0f} % of their time. The other thread is the inferred lock holder "
           f"(qperf records no lock owner); in {lv.raised} of these {n} waits its priority reached {lv.prio} during "
           f"its request.")
    ex = lv.example
    if ex is not None:
        h = ex.holders[0]
        txt += (f" Example: {rep._comm(ex.waiter.client_pid)} tid {ex.waiter.client_tid} (priority {lv.prio}) -> "
                f"{lv.comm} tid {ex.waiter.server_tid} waits for a lock while {lv.comm} tid {h.server_tid} serves "
                f"{rep._comm(h.client_pid)} tid {h.client_tid} (priority {h.msg_prio}, reached {h.server_prio_max})")
        nh = ex.next_hop
        if nh is not None:
            txt += (f" and is waiting on {rep._comm(nh.server_pid)} tid {nh.server_tid}"
                    + (f" (received at {nh.server_prio_rcv})" if nh.server_prio_rcv >= 0 else ""))
        txt += "."
    if lv.unknown or lv.ambiguous:
        txt += (f" Not counted: {lv.ambiguous} waits with more than one candidate holder, {lv.unknown} with none.")
    return txt


def findings(rep: Report, min_share: float = 0.05) -> list[str]:
    return [describe(rep, lv) for lv in sorted(ledger(rep).values(), key=lambda v: -v.inv_time)
            if lv.time and lv.inv_time / lv.time >= min_share]
