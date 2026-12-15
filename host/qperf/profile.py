"""Build one call path per sample, joined across QNX message passing with the exact join.

Inputs: qps samples (stacks, states, `cc`/`cc_read` times) and, when a trace was recorded, qjoin records:
  ipc      client thread -> exact server thread, receive/reply times, server priority during the service
  oncpu    at each qps round: the thread running on every CPU (and the one qps displaced on its own CPU)
  cputime  exact RUNNING time per thread over the trace

Views:
  oncpu (default)  samples of threads that were on a CPU at that round, by the trace (without a trace: the state
                   qps read, labelled "naive"). A server thread that is serving a message gets the client's
                   call chain as a prefix: server work shows under the client that caused it, across both hops.
  wall             every sampled thread in every state; a REPLY-blocked thread's path continues into the
                   server thread that holds its message (thread time, not CPU time).

Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import bisect
import os
from collections import Counter
from dataclasses import dataclass, field

from .join import Ipc, IpcIndex
from .sample import Profile, Sample
from .symbolize import Symbolizer
from .unwind import Unwinder

MAX_HOPS = 6
DISPLACE_US = 500.0       # qps wake-up to its round event; a thread that left its CPU as READY this close was displaced by qps
STATE_READY = 2           # QNX thread state numbers as written by qjoin (sys/states.h)
STATE_NAMES = {0: "DEAD", 1: "RUNNING", 2: "READY", 3: "STOPPED", 4: "SEND", 5: "RECEIVE", 6: "REPLY", 7: "MQ_SEND",
               8: "MQ_RECEIVE", 9: "WAITPAGE", 10: "SIGSUSPEND", 11: "SIGWAITINFO", 12: "NANOSLEEP", 13: "MUTEX",
               14: "CONDVAR", 15: "JOIN", 16: "INTR", 17: "SEM", 18: "WAITCTX", 19: "RWLOCK_READ",
               20: "RWLOCK_WRITE", 21: "BARRIER", 22: "PIPE", 24: "CREATE", 25: "DESTROY", 26: "MUON_MUTEX",
               27: "TRACEBUFFER", 28: "INTR_ATTACH_EV", 29: "TIMER_DELEGATE", 30: "SEND_NOTIFY"}   # <sys/states.h>, 8.0
SYSTEM_PREFIXES = ("/proc/boot/", "/usr/lib/", "/lib/", "/system/lib/")


@dataclass
class Stats:
    samples: int = 0
    counted: int = 0
    oncpu_source: str = "naive"
    joined_hops: int = 0
    server_samples_for_client: int = 0
    client_not_sampled: int = 0
    client_other_instant: int = 0
    oncpu_captured_blocked: int = 0   # on a CPU at the round, but blocked by the time the hold took effect
    oncpu_displaced: int = 0          # counted on-CPU because qps itself took the CPU from the thread
    above_sampler: list = field(default_factory=list)   # threads seen above qps's priority
    reply_blocked: int = 0
    reply_joined: int = 0
    send_queued: int = 0
    boosted: int = 0
    served_below_client: int = 0
    outside_trace: int = 0              # samples taken before or after the kernel trace (not counted)
    trace_dropped: int = 0              # kernel-trace buffers lost (qjoin_summary.dropped_buffers)
    thread_table_full: int = 0          # qjoin thread events dropped because its per-thread table was full
    stop_reasons: Counter = field(default_factory=Counter)
    frames_total: int = 0


@dataclass
class Path:
    frames: list[str]          # root -> leaf
    kinds: list[str]           # per frame: "proc", "fn", "seam", "system", "note"
    weight: int = 1
    sample: Sample | None = None


class ServerIndex:
    """Which message was a server thread serving at time t?"""

    def __init__(self, recs: list[Ipc]):
        self.by_server: dict[tuple[int, int], list[Ipc]] = {}
        for r in recs:
            self.by_server.setdefault((r.server_pid, r.server_tid), []).append(r)
        for v in self.by_server.values():
            v.sort(key=lambda r: r.t_rcv)
        self.keys = {k: [r.t_rcv for r in v] for k, v in self.by_server.items()}

    def serving(self, pid: int, tid: int, t: int) -> Ipc | None:
        v = self.by_server.get((pid, tid))
        if not v:
            return None
        i = bisect.bisect_right(self.keys[(pid, tid)], t) - 1
        if i < 0:
            return None
        r = v[i]
        return r if (r.t_rep is None or r.t_rep >= t) else None


class Report:
    def __init__(self, prof: Profile, trace: list[dict] | None, unw: Unwinder, sym: Symbolizer,
                 view: str = "oncpu", collapse_system: bool = False, tol_us: float = 10.0, split_threads: bool = False):
        if view not in ("oncpu", "wall"):
            raise ValueError("view must be oncpu or wall")
        self.prof, self.unw, self.sym, self.view = prof, unw, sym, view
        self.collapse = collapse_system
        self.split = split_threads
        self.stats = Stats()
        trace = trace or []
        ipcs = IpcIndex.from_records(trace)
        self.client_idx = ipcs
        self.server_idx = ServerIndex([r for v in ipcs.by_client.values() for r in v])
        for r in (r for v in ipcs.by_client.values() for r in v):   # once per message, whatever is drawn later
            p0, p1 = r.server_prio_rcv, r.server_prio_max
            if p1 > p0 >= 0:
                self.stats.boosted += 1
            if r.msg_prio >= 0 and max(p0, p1) < r.msg_prio:
                self.stats.served_below_client += 1
        cps = prof.meta.get("cycles_per_sec") or 0
        self.tol = int(cps * tol_us / 1e6) if cps else 0
        self.cps = cps
        self.oncpu = sorted((r for r in trace if r.get("type") == "oncpu"), key=lambda r: r["cc"])
        self.oncpu_cc = [r["cc"] for r in self.oncpu]
        self.cputime = {(int(r["pid"]), int(r["tid"])): r for r in trace if r.get("type") == "cputime"}
        self.stats.trace_dropped = sum(int(r.get("dropped_buffers") or 0) for r in trace if r.get("type") == "qjoin_summary")
        self.stats.thread_table_full = sum(int(r.get("thread_table_full") or 0) for r in trace if r.get("type") == "qjoin_summary")
        self.runs: dict[tuple[int, int], list[dict]] = {}
        for r in trace:
            if r.get("type") == "run":
                self.runs.setdefault((int(r["pid"]), int(r["tid"])), []).append(r)
        for v in self.runs.values():
            v.sort(key=lambda r: r["t0"])
        self.run_t0 = {k: [r["t0"] for r in v] for k, v in self.runs.items()}
        # state changes off the CPU (qjoin "st" records; absent in older traces): (t, state) per thread, by time
        self.states: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for r in trace:
            if r.get("type") == "st":
                self.states.setdefault((int(r["pid"]), int(r["tid"])), []).append((int(r["t"]), int(r["s"])))
        for v in self.states.values():
            v.sort()
        self.state_t = {k: [x[0] for x in v] for k, v in self.states.items()}
        self.stats.oncpu_source = ("trace intervals" if self.runs else "trace round snapshot") if (self.runs or self.oncpu) else "naive"
        spans = [(int(r["t_first"]), int(r["t_first"]) + int(r["span"])) for r in trace
                 if r.get("type") == "cputime" and "t_first" in r and "span" in r]
        self.trace_span = (min(a for a, _ in spans), max(b for _, b in spans)) if spans else None
        hz = prof.meta.get("hz") or 0
        self.period = int(cps / hz) if cps and hz else 0   # one sampling period in cycles
        self.by_round: dict[tuple[int, int, int], Sample] = {(s.round, s.pid, s.tid): s for s in prof.samples}
        self._names_cache: dict[int, tuple[list[str], list[str]]] = {}

    # ---------- stacks ----------
    def _names(self, s: Sample) -> tuple[list[str], list[str]]:
        key = id(s)
        if key in self._names_cache:
            return self._names_cache[key]
        st = self.unw.unwind(s, self.prof.maps.get(s.pid, []))
        # reaching the process or thread entry point is a complete stack, whatever the last unwind step said (a
        # program's _start often has no unwind table); judged on the real name, before --collapse-system renames it
        complete = st.stop == "end-of-stack" or bool(st.frames and self.sym.name(st.frames[-1]) in ("_start", "__thread_entry"))
        self.stats.stop_reasons["end-of-stack" if complete else st.stop] += 1
        self.stats.frames_total += len(st.frames)
        names, kinds = [], []
        for f in reversed(st.frames):
            system = f.module is not None and f.module.startswith(SYSTEM_PREFIXES)
            if self.collapse and system:
                if kinds and kinds[-1] == "system":
                    continue
                names.append("[QNX system code]")
                kinds.append("system")
            else:
                names.append(self.sym.name(f))
                kinds.append("system" if system else "fn")
        if not complete and s.stack:
            names.insert(0, f"[stack cut: {st.stop}]")
            kinds.insert(0, "note")
        self._names_cache[key] = (names, kinds)
        return names, kinds

    def _root(self, s: Sample) -> str:
        """Bottom box of a stack: the process, or with --split-threads the thread and its priority."""
        base = f"{self._comm(s.pid)} ({s.pid})"
        return f"{base} tid {s.tid} · prio {s.prio}" if self.split else base

    def _comm(self, pid: int) -> str:
        return self.prof.comms.get(pid, str(pid))

    def gap_states(self, key: tuple[int, int], lo: int, hi: int, left: int) -> list[tuple[int, int, int]]:
        """Split a gap [lo, hi) of a thread off the CPU into (start, end, state) pieces. It starts in the state the
        thread left the CPU in and changes at every state event inside the gap (a thread can go MUTEX -> READY
        while not running). Without state events (older traces) the whole gap keeps the leaving state."""
        out, cur, start = [], left, lo
        ts = self.state_t.get(key)
        if ts:
            v = self.states[key]
            for i in range(bisect.bisect_right(ts, lo), bisect.bisect_left(ts, hi)):
                t, s = v[i]
                if s != cur:
                    if t > start:
                        out.append((start, t, cur))
                    cur, start = s, max(start, t)
        if hi > start:
            out.append((start, hi, cur))
        return out

    # ---------- on-CPU ----------
    def run_at(self, s: Sample) -> dict | None:
        """The RUNNING interval of this thread that contains the sample's start time, if any."""
        k = (s.pid, s.tid)
        v = self.runs.get(k)
        if not v:
            return None
        i = bisect.bisect_right(self.run_t0[k], s.cc) - 1
        return v[i] if i >= 0 and v[i]["t1"] >= s.cc else None

    def _displaced_index(self) -> list:
        """Per qps round: the sampled thread that qps itself pushed off its CPU, i.e. the RUNNING interval on the
        round's CPU that ended as READY at most DISPLACE_US before qps's round event (qps had just woken up)."""
        if hasattr(self, "_disp"):
            return self._disp
        by_cpu: dict[int, list] = {}
        for v in self.runs.values():
            for r in v:
                by_cpu.setdefault(r["cpu"], []).append(r)
        ends = {}
        for c, v in by_cpu.items():
            v.sort(key=lambda r: r["t1"])
            ends[c] = [r["t1"] for r in v]
        win = self.cps * DISPLACE_US / 1e6 if self.cps else 0
        self._disp = []
        for o in self.oncpu:
            hit = None
            v, e = by_cpu.get(o["cpu"]), ends.get(o["cpu"])
            if v:
                i = bisect.bisect_right(e, o["t"]) - 1
                if i >= 0 and v[i]["left"] == STATE_READY and o["t"] - v[i]["t1"] <= win:
                    hit = (v[i]["pid"], v[i]["tid"])
            self._disp.append(hit)
        return self._disp

    def displaced_by_sampler(self, s: Sample) -> bool:
        """True if qps itself took the CPU from s's thread at the start of this round and the thread was still READY
        when it was sampled: it was on a CPU until the sampler pushed it off (on one CPU this is the only way a
        sampler running above its target ever sees it running)."""
        if not self.oncpu or s.state != "READY":
            return False
        i = bisect.bisect_right(self.oncpu_cc, s.cc) - 1
        if i < 0:
            return False
        if self.period and s.cc - self.oncpu_cc[i] > self.period:   # that round event is from an earlier round
            return False
        return self._displaced_index()[i] == (s.pid, s.tid)

    def on_cpu(self, s: Sample) -> bool:
        if self.runs:
            if self.run_at(s) is not None:
                return True
            if self.displaced_by_sampler(s):
                self.stats.oncpu_displaced += 1
                return True
            return False
        if not self.oncpu:
            return s.state == "RUNNING"
        i = bisect.bisect_right(self.oncpu_cc, s.cc) - 1
        if i < 0:
            return False
        r = self.oncpu[i]
        for j, x in enumerate(r["running"]):
            if j != r["cpu"] and x[0] == s.pid and x[1] == s.tid:
                return True
        pre = r.get("preempted")
        return bool(pre and pre[0] == s.pid and pre[1] == s.tid)

    # ---------- seams ----------
    def _seam(self, ipc: Ipc) -> str:
        p0, p1 = ipc.server_prio_rcv, ipc.server_prio_max
        prio = f"prio {p0}" if p1 in (-1, p0) else f"prio {p0}→{p1}"
        flag = ""
        if ipc.msg_prio >= 0 and max(p0, p1) < ipc.msg_prio:
            flag = f" · served below client prio {ipc.msg_prio}"
        return f"[MsgSend → {self._comm(ipc.server_pid)} tid {ipc.server_tid} · {prio}{flag}]"

    def _client_prefix(self, s: Sample, depth: int = 0) -> tuple[list[str], list[str]]:
        """Frames of the client chain that s (a server thread) is working for, root first, ending at the seam."""
        if depth >= MAX_HOPS:
            return ["[hop limit]"], ["note"]
        ipc = self.server_idx.serving(s.pid, s.tid, s.cc_read or s.cc)
        if ipc is None:
            return [], []
        c = self.by_round.get((s.round, ipc.client_pid, ipc.client_tid))
        self.stats.joined_hops += 1
        # the client's stack is used only if, when it was read, the client was still waiting for this very message
        if c is not None:
            t = c.cc_read or c.cc
            same = (c.held_state == "REPLY" and c.blocked is not None and c.blocked.pid == ipc.server_pid
                    and ipc.t_rcv - self.tol <= t and (ipc.t_rep is None or t <= ipc.t_rep + self.tol))
            if not same:
                self.stats.client_other_instant += 1
                return ([f"{self._comm(ipc.client_pid)} ({ipc.client_pid}) tid {ipc.client_tid} [stack not captured during this request]",
                         self._seam(ipc)], ["proc", "seam"])
        if c is None:
            self.stats.client_not_sampled += 1
            return ([f"{self._comm(ipc.client_pid)} ({ipc.client_pid}) tid {ipc.client_tid} [not sampled]", self._seam(ipc)],
                    ["proc", "seam"])
        up_n, up_k = self._client_prefix(c, depth + 1)
        n, k = self._names(c)
        root = [] if up_n else [self._root(c)]
        rk = [] if up_n else ["proc"]
        return up_n + root + n + [self._seam(ipc)], up_k + rk + k + ["seam"]

    def _wall_chain(self, s: Sample) -> tuple[list[str], list[str]]:
        n, k = self._names(s)
        frames, kinds = [self._root(s)] + n, ["proc"] + k
        cur, seen = s, {(s.pid, s.tid)}
        for _ in range(MAX_HOPS):
            hs = cur.held_state or cur.state
            if hs == "SEND" and cur.blocked:
                self.stats.send_queued += 1
                frames.append(f"[queued at {self._comm(cur.blocked.pid)}: not received yet]"); kinds.append("note")
                break
            if hs != "REPLY" or not cur.blocked:
                if hs not in ("RUNNING", "READY", "STOPPED"):
                    frames.append(f"[{hs}]"); kinds.append("note")
                break
            self.stats.reply_blocked += 1
            c = self.client_idx.find(cur.pid, cur.tid, cur.blocked.pid, cur.cc_read or cur.cc, self.tol)
            inside = [r for r in c if r.t_rcv <= (cur.cc_read or cur.cc) and (r.t_rep is None or r.t_rep >= (cur.cc_read or cur.cc))]
            ipc = inside[0] if len(inside) == 1 else (c[0] if len(c) == 1 else None)
            if ipc is None:
                frames.append(f"[REPLY → {self._comm(cur.blocked.pid)}: not joined]"); kinds.append("note")
                break
            self.stats.reply_joined += 1
            frames.append(self._seam(ipc)); kinds.append("seam")
            srv = self.by_round.get((cur.round, ipc.server_pid, ipc.server_tid))
            if srv is None or (srv.pid, srv.tid) in seen:
                frames.append("[server thread not sampled]" if srv is None else "[cycle]"); kinds.append("note")
                break
            ts = srv.cc_read or srv.cc   # threads are read one at a time: the server's sample may be from another moment
            if not (ipc.t_rcv - self.tol <= ts and (ipc.t_rep is None or ts <= ipc.t_rep + self.tol)):
                frames.append("[server thread sampled outside this request]"); kinds.append("note")
                break
            seen.add((srv.pid, srv.tid))
            n, k = self._names(srv)
            frames += n; kinds += k
            cur = srv
        return frames, kinds

    def above_sampler(self) -> list[tuple[str, int, int, int]]:
        """Threads seen at a priority above qps's own: while they run on qps's CPU, qps cannot see them running, so
        the flame graph under-counts them (their CPU time in the trace table is still exact)."""
        sp = self.prof.meta.get("sampler_prio")
        if sp is None:
            return []
        top: dict[tuple[int, int], int] = {}
        for s in self.prof.samples:
            if s.prio > sp:
                top[(s.pid, s.tid)] = max(top.get((s.pid, s.tid), 0), s.prio)
        return sorted((self._comm(p), p, t, pr) for (p, t), pr in top.items())

    def paths(self) -> list[Path]:
        agg: dict[tuple, Path] = {}
        self.stats.above_sampler = self.above_sampler()
        for s in self.prof.samples:
            self.stats.samples += 1
            if self.trace_span and not (self.trace_span[0] <= s.cc <= self.trace_span[1]):
                self.stats.outside_trace += 1   # the trace says nothing about this moment
                continue
            if self.view == "oncpu":
                if not self.on_cpu(s):
                    continue
                # The thread was on a CPU when the sample started; if it blocked before the hold took effect, its
                # stack shows the blocking call, not the code it was running. Label such samples.
                late = s.held_state not in ("", "RUNNING", "READY", "STOPPED")
                if late:
                    self.stats.oncpu_captured_blocked += 1
                pre_n, pre_k = self._client_prefix(s)
                if pre_n:
                    self.stats.server_samples_for_client += 1
                root, rk = ([], []) if pre_n else ([self._root(s)], ["proc"])
                n, k = self._names(s)
                frames, kinds = pre_n + root + n, pre_k + rk + k
                if late:
                    frames, kinds = frames + ["[read after it blocked]"], kinds + ["note"]
            else:
                frames, kinds = self._wall_chain(s)
            self.stats.counted += 1
            key = (tuple(frames), tuple(kinds))
            if key in agg:
                agg[key].weight += 1
            else:
                agg[key] = Path(frames, kinds, 1, s)
        return list(agg.values())


def thread_cpu_table(rep: Report) -> list[tuple[str, int, int, float]]:
    """(process, pid, tid, share of the trace span on a CPU) for the sampled processes, from the trace."""
    pids = set(rep.prof.comms) | {s.pid for s in rep.prof.samples}
    rows = []
    for (pid, tid), r in rep.cputime.items():
        if pid in pids and r.get("span"):
            rows.append((rep._comm(pid), pid, tid, r["cycles"] / r["span"]))
    return sorted(rows, key=lambda x: -x[3])


def basename(p: str) -> str:
    return os.path.basename(p)


def request_timelines(rep: Report, n: int = 5) -> list[dict]:
    """The n slowest top-level requests (sent by a thread that was not itself serving a message at that moment), each
    with the messages nested in it (the server thread's own requests to further servers, recursively) and the samples
    of every thread involved, for a timeline per request. Times are ClockCycles; the renderer converts them."""
    recs = [r for v in rep.client_idx.by_client.values() for r in v if r.t_rep is not None]
    top = sorted((r for r in recs if rep.server_idx.serving(r.client_pid, r.client_tid, r.t_rcv) is None),
                 key=lambda r: r.t_rep - r.t_rcv, reverse=True)[:n]
    by_client: dict[tuple[int, int], list] = {}
    for r in recs:
        by_client.setdefault((r.client_pid, r.client_tid), []).append(r)
    by_thread: dict[tuple[int, int], list[Sample]] = {}
    for s in rep.prof.samples:
        by_thread.setdefault((s.pid, s.tid), []).append(s)
    out = []
    for r in top:
        hops, todo, visited = [], [(r, 0)], {id(r)}
        while todo:
            h, depth = todo.pop()
            hops.append((h, depth))
            for c in by_client.get((h.server_pid, h.server_tid), []):
                if id(c) not in visited and c.t_rcv >= h.t_rcv and c.t_rep <= h.t_rep and depth < MAX_HOPS:
                    visited.add(id(c))
                    todo.append((c, depth + 1))
        rows = [("client", r.client_pid, r.client_tid, [])]
        rows += [(f"hop {d + 1}", h.server_pid, h.server_tid, [(h.t_rcv, h.t_rep, rep._seam(h))]) for h, d in sorted(hops, key=lambda x: (x[1], x[0].t_rcv))]
        seen, rows2 = set(), []
        for label, pid, tid, bars in rows:
            key = (pid, tid)
            if key in seen:
                for row in rows2:
                    if (row["pid"], row["tid"]) == key:
                        row["bars"] += bars
                continue
            seen.add(key)
            marks = []
            for s in by_thread.get(key, []):
                t = s.cc_read or s.cc
                if r.t_rcv <= t <= r.t_rep:
                    names, kinds = rep._names(s)
                    leaf = next((x for x, k in zip(reversed(names), reversed(kinds)) if k in ("fn", "system")), "?")
                    marks.append((t, leaf, s.held_state or s.state))
            # the thread's RUNNING intervals in the window, and the gaps between them labelled with the state it left
            # the CPU for (READY: waiting for a CPU; MUTEX/CONDVAR/SEM: waiting for a lock; REPLY/SEND: waiting on a
            # server; ...), from the kernel trace
            rr = sorted((x for x in rep.runs.get(key, []) if x["t1"] > r.t_rcv and x["t0"] < r.t_rep), key=lambda x: x["t0"])
            runs = [(max(x["t0"], r.t_rcv), min(x["t1"], r.t_rep)) for x in rr]
            gaps = []
            spans = [(max(a["t1"], r.t_rcv), min(b["t0"], r.t_rep), a["left"]) for a, b in zip(rr, rr[1:]) if b["t0"] > a["t1"]]
            if rr and rr[-1]["t1"] < r.t_rep:
                spans.append((rr[-1]["t1"], r.t_rep, rr[-1]["left"]))
            for glo, ghi, left in spans:
                for a0, a1, st in rep.gap_states(key, glo, ghi, left):
                    gaps.append((a0, a1, STATE_NAMES.get(st, str(st))))
            rows2.append({"label": label, "pid": pid, "tid": tid, "comm": rep._comm(pid), "bars": bars, "marks": marks,
                          "runs": runs, "gaps": gaps})
        out.append({"t0": r.t_rcv, "t1": r.t_rep, "client": f"{rep._comm(r.client_pid)} ({r.client_pid}) tid {r.client_tid}",
                    "rows": rows2})
    return out


GROUP = {"READY": "CPU wait", "MUTEX": "lock", "MUON_MUTEX": "lock", "CONDVAR": "lock", "SEM": "lock", "RWLOCK_READ": "lock",
         "RWLOCK_WRITE": "lock", "REPLY": "server", "SEND": "server", "STOPPED": "held by qps"}


def hop_breakdown(rep: Report) -> dict[int, dict]:
    """Per server process: how its threads spent the time they held requests (receive to reply), over every request
    in the trace: running, waiting for a lock, for a CPU, on the next server, held by qps. From RUNNING intervals and
    the state events in the gaps between them (see gap_states)."""
    runs = {k: v for k, v in rep.runs.items()}
    t0s = {k: [x["t0"] for x in v] for k, v in runs.items()}
    out: dict[int, dict] = {}
    for v in rep.client_idx.by_client.values():
        for r in v:
            if r.t_rep is None:
                continue
            key = (r.server_pid, r.server_tid)
            rr = runs.get(key)
            if not rr:
                continue
            d = out.setdefault(r.server_pid, {"comm": rep._comm(r.server_pid), "n": 0, "held": 0, "parts": Counter(), "durs": []})
            d["n"] += 1
            d["held"] += r.t_rep - r.t_rcv
            d["durs"].append(r.t_rep - r.t_rcv)
            i = max(0, bisect.bisect_right(t0s[key], r.t_rcv) - 1)
            prev = None
            while i < len(rr) and rr[i]["t0"] < r.t_rep:
                x = rr[i]
                lo, hi = max(x["t0"], r.t_rcv), min(x["t1"], r.t_rep)
                if hi > lo:
                    d["parts"]["run"] += hi - lo
                if prev is not None:
                    glo, ghi = max(prev["t1"], r.t_rcv), min(x["t0"], r.t_rep)
                    for a0, a1, st in rep.gap_states(key, glo, ghi, prev["left"]):
                        d["parts"][GROUP.get(STATE_NAMES.get(st, ""), "other")] += a1 - a0
                prev = x
                i += 1
            if prev is not None and prev["t1"] < r.t_rep:
                for a0, a1, st in rep.gap_states(key, max(prev["t1"], r.t_rcv), r.t_rep, prev["left"]):
                    d["parts"][GROUP.get(STATE_NAMES.get(st, ""), "other")] += a1 - a0
    return out


LOCK_STATES = ("MUTEX", "MUON_MUTEX", "CONDVAR", "SEM", "RWLOCK_READ", "RWLOCK_WRITE")
_LOCK_PRIMS = ("pthread_", "Sync", "sem_", "_mutex", "__mutex", "__cond", "__rw")


def lock_callers(rep: Report, pid: int, limit: int = 3000):
    """The function that most often takes the lock a process's threads wait on: the first frame outside the lock
    primitives (pthread_mutex_lock, SyncMutexLock_r, ...) in its samples in a lock state. Returns (name, n, total)."""
    c, tot = Counter(), 0
    for s in rep.prof.samples:
        if s.pid != pid or (s.held_state or s.state) not in LOCK_STATES:
            continue
        if rep.server_idx.serving(s.pid, s.tid, s.cc_read or s.cc) is None:   # an idle pool thread, not a request
            continue
        tot += 1
        if tot > limit:
            break
        st = rep.unw.unwind(s, rep.prof.maps.get(s.pid, []))
        for f in st.frames:   # innermost first
            nm = rep.sym.name(f)
            if not nm.startswith(_LOCK_PRIMS):
                c[nm] += 1
                break
    if not c:
        return None
    fn, n = c.most_common(1)[0]
    return fn, n, min(tot, limit)


def findings(rep: Report, bd: dict[int, dict]) -> list[str]:
    """Plain-language findings from the exact numbers above; each names where to look. Rules, not guesses."""
    out = []
    us = 1e6 / rep.cps if rep.cps else 0
    if rep.stats.trace_dropped:
        out.append(f"WARNING: the kernel trace lost {rep.stats.trace_dropped} buffers, so some messages and running "
                   f"intervals are missing: the join and the time breakdown below may be incomplete. Record with fewer "
                   f"processes or a shorter window.")
    for pid, d in sorted(bd.items(), key=lambda kv: -kv[1]["held"]):
        if not d["held"]:
            continue
        sh = {k: v / d["held"] for k, v in d["parts"].items()}
        med = sorted(d["durs"])[len(d["durs"]) // 2] * us
        name = f"{d['comm']} ({pid})"
        if sh.get("lock", 0) >= 0.2:
            txt = (f"Requests to {name} spent {100 * sh['lock']:.0f} % of their time waiting for a lock (median "
                   f"request {med:.0f} us): its threads take turns on a lock. The flame graph with --view wall "
                   f"shows where they wait (their samples in the MUTEX state).")
            callers = lock_callers(rep, pid)
            if callers:
                fn, n, tot = callers
                txt += f" {n} of its {tot} samples waiting on a lock were taking it in {fn}."
                if fn.startswith(("_resmgr", "resmgr_", "iofunc_", "dispatch_")):
                    txt += (" That is the resource-manager framework, before your io_* handler. Its default lock_ocb "
                            "callout (iofunc_lock_ocb_default) locks the attribute structure for each message. If "
                            "your handler waits on something that does not use the attribute or OCB, it can call "
                            "iofunc_attr_unlock() before the wait and iofunc_attr_lock() after (as this project's "
                            "qd_sensor demo does).")
            out.append(txt)
        if sh.get("CPU wait", 0) >= 0.2:
            out.append(f"Requests to {name} spent {100 * sh['CPU wait']:.0f} % of their time ready but not running: "
                       f"higher-priority threads had the CPUs.")
        if sh.get("server", 0) >= 0.5:
            out.append(f"Requests to {name} spent {100 * sh['server']:.0f} % of their time waiting on the next server: "
                       f"follow its seam in the flame graph.")
        if sh.get("run", 0) >= 0.6:
            out.append(f"Requests to {name} spent {100 * sh['run']:.0f} % of their time running: the cost is its own "
                       f"code; see its functions under the seam.")
    if rep.stats.served_below_client:
        out.append(f"{rep.stats.served_below_client} messages were served below their client's priority.")
    return out
