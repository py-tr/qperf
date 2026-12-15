"""Exact client -> server-thread join.

qjoin (on the target) turns the kernel trace into `ipc` records: for every message, the client thread, the exact
server thread that received it, and the ClockCycles times of the receive and of the reply. qps samples carry
`cc_read`, the ClockCycles time at which the held thread's state was read.

Rule: a sample of a thread that is REPLY-blocked on server process S at time t belongs to the message from that
client thread to S whose receive is at or before t and whose reply is at or after t. A small tolerance covers the
gap between the kernel's state change and the trace timestamp of the kernel call.

Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass


@dataclass
class Ipc:
    client_pid: int
    client_tid: int
    server_pid: int
    server_tid: int
    t_rcv: int
    t_rep: int | None          # None: still open when the trace ended
    msg_prio: int = -1
    server_prio_rcv: int = -1
    server_prio_min: int = -1
    server_prio_max: int = -1
    rcvid: int = 0


class IpcIndex:
    def __init__(self, records: list[Ipc]):
        self.by_client: dict[tuple[int, int, int], list[Ipc]] = {}
        for r in records:
            self.by_client.setdefault((r.client_pid, r.client_tid, r.server_pid), []).append(r)
        for v in self.by_client.values():
            v.sort(key=lambda r: r.t_rcv)
        self.keys = {k: [r.t_rcv for r in v] for k, v in self.by_client.items()}

    @classmethod
    def from_records(cls, recs: list[dict]) -> "IpcIndex":
        out = []
        for d in recs:
            if d.get("type") != "ipc":
                continue
            # numbers only: a damaged or crafted file must not carry text into the report pages
            i = lambda k, dflt=None: int(d[k]) if dflt is None else int(d.get(k, dflt))   # noqa: E731
            out.append(Ipc(i("client_pid"), i("client_tid"), i("server_pid"), i("server_tid"), i("t_rcv"),
                           None if d.get("t_rep") is None else int(d["t_rep"]),
                           i("msg_prio", -1), i("server_prio_rcv", -1), i("server_prio_min", -1),
                           i("server_prio_max", -1), i("rcvid", 0)))
        return cls(out)

    def find(self, client_pid: int, client_tid: int, server_pid: int, t: int, tol: int) -> list[Ipc]:
        """Messages from this client thread to server_pid that were being served at time t (+- tol)."""
        k = (client_pid, client_tid, server_pid)
        v = self.by_client.get(k)
        if not v:
            return []
        i = bisect.bisect_right(self.keys[k], t + tol)
        out = []
        # walk back over candidates received before t + tol; stop once replies are clearly before t
        j = i - 1
        while j >= 0:
            r = v[j]
            if r.t_rep is None or r.t_rep >= t - tol:
                out.append(r)
            elif r.t_rep < t - tol and len(out) == 0 and j < i - 3:
                break
            j -= 1
            if i - j > 8:
                break
        return out


def join_sample(sample: dict, idx: IpcIndex, tol: int) -> tuple[str, Ipc | None]:
    """Returns (status, ipc). status: joined | unmatched | ambiguous | not_reply."""
    if sample.get("held_state") != "REPLY" or "blocked" not in sample:
        return "not_reply", None
    t = sample.get("cc_read") or sample.get("cc")
    c = idx.find(sample["pid"], sample["tid"], sample["blocked"]["pid"], t, tol)
    if len(c) == 1:
        return "joined", c[0]
    if not c:
        return "unmatched", None
    # more than one candidate only if two messages overlap within the tolerance: take the one that contains t
    inside = [r for r in c if r.t_rcv <= t and (r.t_rep is None or r.t_rep >= t)]
    if len(inside) == 1:
        return "joined", inside[0]
    return "ambiguous", None
