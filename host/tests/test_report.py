"""Unit tests for the host-side report logic that needs no QNX target: the gap labelling of the per-request time
breakdown, the lock finding, and the diff helpers. Run from the repository root:

  python3 -m unittest discover -s host/tests -v

Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""
import functools
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from qperf import diff                                                                   # noqa: E402
from qperf.join import Ipc                                                               # noqa: E402
from qperf.profile import Report, findings, hop_breakdown, lock_callers                  # noqa: E402

READY, MUTEX, REPLY = 2, 13, 6
SRV = (500, 2)          # server pid, tid


def fake_report(runs=None, states=None, ipcs=None, samples=None, frames=None, cps=1_000_000, serving=lambda pid, tid, t: True):
    """The parts of Report these functions use, without parsing any recording."""
    rep = SimpleNamespace()
    rep.runs = runs or {}
    rep.states = states or {}
    rep.state_t = {k: [t for t, _ in v] for k, v in rep.states.items()}
    rep.client_idx = SimpleNamespace(by_client={("c",): ipcs or []})
    rep.cps = cps
    rep.stats = SimpleNamespace(served_below_client=0, trace_dropped=0)
    rep._comm = lambda pid: "srv" if pid == SRV[0] else str(pid)
    rep.gap_states = functools.partial(Report.gap_states, rep)
    rep.prof = SimpleNamespace(samples=samples or [], maps={})
    rep.unw = SimpleNamespace(unwind=lambda s, maps: SimpleNamespace(frames=frames[id(s)]))
    rep.sym = SimpleNamespace(name=lambda f: f)
    rep.server_idx = SimpleNamespace(serving=serving)
    return rep


class GapStates(unittest.TestCase):
    def test_no_events_keeps_the_leaving_state(self):
        rep = fake_report()
        self.assertEqual(rep.gap_states(SRV, 10, 50, MUTEX), [(10, 50, MUTEX)])

    def test_mutex_handed_over_becomes_ready(self):
        # the thread left its CPU waiting for a mutex; at 30 the mutex was handed over (READY) without it running
        rep = fake_report(states={SRV: [(10, MUTEX), (30, READY)]})
        self.assertEqual(rep.gap_states(SRV, 10, 50, MUTEX), [(10, 30, MUTEX), (30, 50, READY)])

    def test_events_outside_the_gap_are_ignored(self):
        rep = fake_report(states={SRV: [(5, READY), (60, MUTEX)]})
        self.assertEqual(rep.gap_states(SRV, 10, 50, REPLY), [(10, 50, REPLY)])

    def test_empty_gap(self):
        rep = fake_report(states={SRV: [(10, READY)]})
        self.assertEqual(rep.gap_states(SRV, 10, 10, READY), [])


class Breakdown(unittest.TestCase):
    def setUp(self):
        # one request held 0..100: runs 0-10 (leaves for a mutex), the mutex is handed over at 40 (READY), runs
        # 60-70 (leaves REPLY-blocked on the next server) until the reply at 100
        runs = {SRV: [{"t0": 0, "t1": 10, "left": MUTEX}, {"t0": 60, "t1": 70, "left": REPLY}]}
        states = {SRV: [(10, MUTEX), (40, READY), (70, REPLY)]}
        ipc = Ipc(client_pid=7, client_tid=1, server_pid=SRV[0], server_tid=SRV[1], t_rcv=0, t_rep=100)
        self.rep = fake_report(runs=runs, states=states, ipcs=[ipc])

    def test_parts_add_up_and_split_at_state_events(self):
        d = hop_breakdown(self.rep)[SRV[0]]
        self.assertEqual(d["held"], 100)
        self.assertEqual(dict(d["parts"]), {"run": 20, "lock": 30, "CPU wait": 20, "server": 30})

    def test_lock_finding_without_samples(self):
        out = findings(self.rep, hop_breakdown(self.rep))
        self.assertTrue(any("30 % of their time waiting for a lock" in x for x in out), out)
        self.assertFalse(any("were taking it in" in x for x in out), out)


class LockCallers(unittest.TestCase):
    def test_first_frame_outside_the_lock_primitives(self):
        mk = lambda st: SimpleNamespace(pid=SRV[0], tid=SRV[1], cc=5, cc_read=5, state=st, held_state="")   # noqa: E731
        s1, s2, s3 = mk("MUTEX"), mk("MUTEX"), mk("RUNNING")
        frames = {id(s1): ["SyncMutexLock_r", "pthread_mutex_lock", "_resmgr_invoke_handler", "_resmgr_io_handler"],
                  id(s2): ["SyncMutexLock_r", "pthread_mutex_lock", "my_cache_get", "io_read"],
                  id(s3): ["io_read"]}
        rep = fake_report(samples=[s1, s2, s3, s1], frames=frames)
        self.assertEqual(lock_callers(rep, SRV[0]), ("_resmgr_invoke_handler", 2, 3))
        self.assertIsNone(lock_callers(rep, 999))

    def test_resmgr_hint_only_for_framework_callers(self):
        s = SimpleNamespace(pid=SRV[0], tid=SRV[1], cc=5, cc_read=5, state="MUTEX", held_state="")
        runs = {SRV: [{"t0": 0, "t1": 10, "left": MUTEX}]}
        ipc = Ipc(client_pid=7, client_tid=1, server_pid=SRV[0], server_tid=SRV[1], t_rcv=0, t_rep=100)
        for caller, hint in (("_resmgr_invoke_handler", True), ("my_cache_get", False)):
            rep = fake_report(runs=runs, ipcs=[ipc], samples=[s],
                              frames={id(s): ["pthread_mutex_lock", caller]})
            text = " ".join(findings(rep, hop_breakdown(rep)))
            self.assertIn(f"taking it in {caller}", text)
            self.assertEqual("iofunc_attr_unlock()" in text, hint)


class LockCallersOnlyInRequests(unittest.TestCase):
    def test_idle_pool_threads_waiting_on_a_lock_are_not_counted(self):
        busy = SimpleNamespace(pid=SRV[0], tid=2, cc=5, cc_read=5, state="MUTEX", held_state="")
        idle = SimpleNamespace(pid=SRV[0], tid=3, cc=5, cc_read=5, state="CONDVAR", held_state="")
        frames = {id(busy): ["pthread_mutex_lock", "handler_lock"], id(idle): ["pthread_cond_wait", "pool_wait"]}
        rep = fake_report(samples=[busy, idle, idle, idle], frames=frames, serving=lambda pid, tid, t: "serving" if tid == 2 else None)
        self.assertEqual(lock_callers(rep, SRV[0]), ("handler_lock", 1, 1))


class Loading(unittest.TestCase):
    def test_ids_from_the_join_file_are_numbers(self):
        from qperf.join import IpcIndex
        rec = {"type": "ipc", "client_pid": "7", "client_tid": 1, "server_pid": 500, "server_tid": 2, "t_rcv": 0, "t_rep": None}
        ipc = IpcIndex.from_records([rec]).by_client[(7, 1, 500)][0]
        self.assertEqual((ipc.client_pid, ipc.t_rep), (7, None))
        with self.assertRaises(ValueError):
            IpcIndex.from_records([dict(rec, server_tid="<script>alert(1)</script>")])

    def test_only_a_cut_last_line_is_skipped(self):
        from qperf.sample import parse_records
        meta = '{"type":"meta","cycles_per_sec":1000}'
        self.assertTrue(parse_records([meta, "", '{"type":"samp']).truncated)
        with self.assertRaises(ValueError):
            parse_records([meta, '{"type":"samp', meta])

    def test_trace_loader_streams_with_the_same_rule(self):
        import tempfile
        from qperf.cli import load_trace
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "join.jsonl")
            with open(p, "w") as f:
                f.write('{"type":"run","pid":1,"tid":1}\n{"type":"qjoin_summary"}\n{"type":"ip')
            self.assertEqual(len(load_trace(p)), 2)
            with open(p, "w") as f:
                f.write('{"type":"run"\n{"type":"qjoin_summary"}\n')
            with self.assertRaises(SystemExit):
                load_trace(p)


class CompleteStacks(unittest.TestCase):
    """A stack that reaches the process or thread entry point is complete even when the last unwind step found no
    unwind table (a program's _start often has none), also when --collapse-system renames the entry point."""
    def names(self, frames, stop, collapse):
        from collections import Counter
        s = SimpleNamespace(pid=1, stack=b"x")
        f = [SimpleNamespace(name=n, module=m) for n, m in frames]          # innermost first
        rep = SimpleNamespace(_names_cache={}, collapse=collapse, prof=SimpleNamespace(maps={}),
                              stats=SimpleNamespace(stop_reasons=Counter(), frames_total=0),
                              unw=SimpleNamespace(unwind=lambda s, maps: SimpleNamespace(frames=f, stop=stop)),
                              sym=SimpleNamespace(name=lambda fr: fr.name))
        return Report._names(rep, s), rep.stats.stop_reasons

    def test_main_thread_ending_at_start_without_cfi(self):
        (names, _), reasons = self.names([("pthread_cond_wait", "/usr/lib/libc.so.6"), ("main", "/data/zstd"),
                                          ("_start", "/data/zstd")], "no-cfi", collapse=True)
        self.assertEqual(names[0], "_start")
        self.assertEqual(dict(reasons), {"end-of-stack": 1})

    def test_thread_entry_in_libc_hidden_by_collapse(self):
        (names, _), reasons = self.names([("work", "/data/app"), ("__thread_entry", "/usr/lib/libc.so.6")],
                                         "no-cfi", collapse=True)
        self.assertEqual(names, ["[QNX system code]", "work"])
        self.assertEqual(dict(reasons), {"end-of-stack": 1})

    def test_cut_stack_is_labelled(self):
        (names, _), reasons = self.names([("work", "/data/app"), ("helper", "/data/app")], "no-cfi", collapse=False)
        self.assertEqual(names[0], "[stack cut: no-cfi]")
        self.assertEqual(dict(reasons), {"no-cfi": 1})


class Robustness(unittest.TestCase):
    def test_mcp_answers_bad_requests_instead_of_dying(self):
        from qperf import mcp
        self.assertEqual(mcp.handle([1, 2])["error"]["code"], -32600)
        self.assertEqual(mcp.handle(7)["error"]["code"], -32600)
        self.assertEqual(mcp.handle({"id": 1, "method": "tools/call", "params": 3})["error"]["code"], -32602)
        r = mcp.handle({"id": 2, "method": "tools/call",
                        "params": {"name": "qperf_summary", "arguments": {"dir": "/nonexistent-qperf-dir"}}})
        self.assertTrue(r["result"]["isError"])

    def test_lost_trace_buffers_are_reported_first(self):
        runs = {SRV: [{"t0": 0, "t1": 10, "left": MUTEX}]}
        ipc = Ipc(client_pid=7, client_tid=1, server_pid=SRV[0], server_tid=SRV[1], t_rcv=0, t_rep=100)
        rep = fake_report(runs=runs, ipcs=[ipc])
        rep.stats.trace_dropped = 3
        out = findings(rep, hop_breakdown(rep))
        self.assertTrue(out[0].startswith("WARNING: the kernel trace lost 3 buffers"), out)


def real_report(ipcs, samples_lines=()):
    """A real Report from a minimal recording: meta (+ optional sample lines) and ipc records; no binaries needed."""
    from qperf.sample import parse_records
    prof = parse_records(['{"type":"meta","cycles_per_sec":1000000,"hz":100}', *samples_lines])
    trace = [dict(type="ipc", rcvid=i, msg_prio=-1, server_prio_rcv=10, server_prio_min=10, server_prio_max=10, **r)
             for i, r in enumerate(ipcs)]
    stub = SimpleNamespace(unwind=None, cache=None)
    return Report(prof, trace, stub, SimpleNamespace(name=lambda f: f))


class ReviewFixes(unittest.TestCase):
    def test_sysroot_cannot_be_left(self):
        import tempfile
        from qperf.elfinfo import SymbolPath
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "proc", "boot"))
            open(os.path.join(root, "proc", "boot", "libc.so.6"), "w").close()
            sp = SymbolPath([root])
            self.assertIsNotNone(sp.find("/proc/boot/libc.so.6"))
            for bad in ("/../../etc/passwd", "/proc/../../x", "C:/Windows/x.dll", "\\\\server\\share\\x"):
                self.assertIsNone(sp.find(bad), bad)

    def test_priority_statistics_count_every_message_once(self):
        rec = dict(client_pid=7, client_tid=1, server_pid=500, server_tid=2, t_rcv=0, t_rep=10)
        rep = real_report([dict(rec, server_prio_rcv=10, server_prio_max=30)] * 0 + [rec])
        self.assertEqual(rep.stats.boosted, 0)
        from qperf.sample import parse_records
        prof = parse_records(['{"type":"meta","cycles_per_sec":1000000,"hz":100}'])
        trace = [dict(type="ipc", rcvid=1, msg_prio=30, server_prio_rcv=10, server_prio_min=10, server_prio_max=20, **rec)]
        rep = Report(prof, trace, SimpleNamespace(), SimpleNamespace(name=lambda f: f))
        self.assertEqual((rep.stats.boosted, rep.stats.served_below_client), (1, 1))   # no samples, still counted

    def test_crafted_join_cannot_explode_the_timelines(self):
        import time
        from qperf.profile import request_timelines
        top = dict(client_pid=2, client_tid=1, server_pid=1, server_tid=1, t_rcv=0, t_rep=100)
        loop = dict(client_pid=1, client_tid=1, server_pid=1, server_tid=1, t_rcv=0, t_rep=100)   # serves itself
        rep = real_report([top] + [loop] * 12)
        t0 = time.time()
        out = request_timelines(rep, 1)
        self.assertLess(time.time() - t0, 2.0)
        self.assertLessEqual(sum(len(r["bars"]) for r in out[0]["rows"]), 13)

    def test_a_server_process_keeps_its_own_top_level_requests(self):
        from qperf.profile import request_timelines
        served = dict(client_pid=2, client_tid=1, server_pid=7, server_tid=1, t_rcv=0, t_rep=10)
        own = dict(client_pid=7, client_tid=2, server_pid=9, server_tid=1, t_rcv=20, t_rep=90)   # thread 2 of a server
        out = request_timelines(real_report([served, own]), 5)
        self.assertIn("7) tid 2", " ".join(t["client"] for t in out))

    def test_mcp_survives_more_bad_input(self):
        from qperf import mcp
        r = mcp._answer('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":["x"]}}')
        self.assertEqual(r["error"]["code"], -32602)
        self.assertEqual(mcp._answer("[" * 100000)["error"]["code"], -32700)
        batch = mcp._answer('[{"jsonrpc":"2.0","id":1,"method":"ping"},{"jsonrpc":"2.0","method":"notifications/x"}]')
        self.assertEqual([x["id"] for x in batch], [1])
        init = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
        self.assertIn(init["result"]["protocolVersion"], mcp.SUPPORTED)

    def test_names_cannot_break_the_page_script(self):
        from collections import Counter
        page = diff.html_diff(Counter({"p;<!--<script>": 1}), Counter({"p;</script><b>": 1}), "t")
        script = page[page.index("<script>"):]
        self.assertNotIn("<!--", script)
        self.assertNotIn("</script><b>", script)


def inversion_report(extra_ipcs=(), extra_runs=(), urgent_holder_prio=10):
    """Server 500 with pool threads 2 and 3. Thread 2 serves a request at holder priority 0..100 and runs the whole time.
    Thread 3 receives a priority-30 request at 10, runs 10-20, waits for a lock 20-60, runs 60-90 and replies."""
    from qperf.sample import parse_records
    prof = parse_records(['{"type":"meta","cycles_per_sec":1000000,"hz":100}'])
    ipc = lambda ct, st, t0, t1, mp, pmax: dict(type="ipc", rcvid=ct, client_pid=7, client_tid=ct, server_pid=500,   # noqa: E731
                                                server_tid=st, t_rcv=t0, t_rep=t1, msg_prio=mp, server_prio_rcv=mp,
                                                server_prio_min=mp, server_prio_max=pmax)
    run = lambda st, t0, t1, left: dict(type="run", pid=500, tid=st, t0=t0, t1=t1, left=left)   # noqa: E731
    trace = [ipc(1, 2, 0, 100, urgent_holder_prio, 30), ipc(2, 3, 10, 90, 30, 30),
             run(2, 0, 100, 5), run(3, 10, 20, MUTEX), run(3, 60, 90, 5),
             dict(type="qjoin_summary", dropped_buffers=0), *extra_ipcs, *extra_runs]
    return Report(prof, trace, SimpleNamespace(), SimpleNamespace(name=lambda f: f), view="wall"), trace


class Inversion(unittest.TestCase):
    def test_wait_behind_a_lower_priority_request_is_counted(self):
        from qperf import inversion
        rep, _ = inversion_report()
        lv = inversion.ledger(rep)[(500, 30)]
        self.assertEqual((lv.requests, lv.waits, lv.inv_requests, lv.inv_time, lv.time, lv.raised), (1, 1, 1, 40, 80, 1))
        self.assertEqual(lv.holder_prios, {10: 1})
        self.assertIn("1 of 1 waited for a lock", inversion.findings(rep)[0])

    def test_two_candidate_holders_are_not_counted(self):
        from qperf import inversion
        third = dict(type="ipc", rcvid=9, client_pid=7, client_tid=3, server_pid=500, server_tid=4, t_rcv=0, t_rep=100,
                     msg_prio=10, server_prio_rcv=10, server_prio_min=10, server_prio_max=10)
        rep, _ = inversion_report([third], [dict(type="run", pid=500, tid=4, t0=0, t1=100, left=5)])
        lv = inversion.ledger(rep)[(500, 30)]
        self.assertEqual((lv.ambiguous, lv.inv_requests, lv.inv_time), (1, 0, 0))

    def test_holder_of_equal_priority_is_not_an_inversion(self):
        from qperf import inversion
        rep, _ = inversion_report(urgent_holder_prio=30)
        self.assertEqual(inversion.ledger(rep), {})   # no lower-priority requests to this server at all
        self.assertEqual(inversion.findings(rep), [])

    def test_check_fails_then_passes_with_a_looser_limit(self):
        from qperf import check
        rep, trace = inversion_report()
        res = {name.split(":")[0]: ok for name, ok, _ in check.rules(rep, trace, 0.01, None)}
        self.assertEqual(res, {"trace complete": True, "waits behind lower priority": False})
        res = check.rules(rep, trace, 0.6, 0.6)
        self.assertTrue(all(ok for _, ok, _ in res), res)
        xml = check.junit(check.rules(rep, trace, 0.01, None), "t")
        self.assertIn('failures="1"', xml)


class Diff(unittest.TestCase):
    def test_normalise_drops_pids_and_tids_keeps_priority(self):
        self.assertEqual(diff.normalise("[MsgSend → qd_sensor tid 3 · prio 10→30]"), "[MsgSend → qd_sensor · prio 10→30]")
        self.assertEqual(diff.normalise("qd_reader (299029)"), "qd_reader")

    def test_changes_reports_a_vanished_frame(self):
        before = diff.shares({"a;[MUTEX]": 1, "a;io_read": 1})
        after = diff.shares({"a;io_read": 4})
        ch = {name: (b, a) for name, b, a in diff.changes(before, after)}
        self.assertEqual(ch["[MUTEX]"], (0.5, 0.0))
        self.assertEqual(ch["io_read"], (0.5, 1.0))


class CheckRules(unittest.TestCase):
    """qperf check: per-priority request budgets and the Markdown summary."""

    @staticmethod
    def _rep(durations_us, prio=30, cps=1_000_000):
        reqs = [SimpleNamespace(t_rcv=0, t_rep=int(d * cps / 1e6), msg_prio=prio, server_pid=7) for d in durations_us]
        return SimpleNamespace(cps=cps, client_idx=SimpleNamespace(by_client={(1, 1, 7): reqs}),
                               _comm=lambda pid: "srv")

    def test_budget_uses_the_99th_percentile(self):
        from qperf.check import request_budgets
        rep = self._rep([100] * 99 + [10_000])           # one outlier in 100: p99 stays at 100 us
        (rule, ok, detail), = request_budgets(rep, {30: 500})
        self.assertTrue(ok)
        self.assertIn("1 of 100 over 500 us", detail)
        (rule, ok, detail), = request_budgets(self._rep([900] * 100), {30: 500})
        self.assertFalse(ok)
        self.assertEqual(request_budgets(rep, {10: 500}), [])   # no requests at that priority: no rule

    def test_markdown_summary_and_budget_argument(self):
        import argparse
        from qperf.check import _budget, markdown
        md = markdown([("trace complete", True, "ok"), ("lock share: a|b", False, "65 %")], "rec")
        self.assertIn("**FAIL** (1 passed, 1 failed)", md)
        self.assertIn("| **FAIL** | lock share: a|b | 65 % |", md)
        self.assertEqual(_budget("30=5000"), (30, 5000.0))
        with self.assertRaises(argparse.ArgumentTypeError):
            _budget("30")


if __name__ == "__main__":
    unittest.main()
