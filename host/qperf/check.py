"""qperf check: pass/fail rules over a saved recording, for a CI job.

  qperf check DIR [--max-behind-lower 0.01] [--max-lock-share F] [--junit out.xml]

DIR holds samples.jsonl and join.jsonl (from `qperf record --keep`). Rules, each one line on stdout and one JUnit test
case:
  trace complete       the kernel trace lost no buffers and qjoin finished
  behind lower prio    per server and request priority (when lower-priority requests go to the same server): the share
                       of those requests' time spent waiting for a lock while exactly one other thread of that server
                       served a lower-priority request (see inversion.py) is at most --max-behind-lower
  lock share           (only with --max-lock-share) per server: the share of request time waiting for a lock
  request budget       (only with --max-request-us PRIO=US) per server: the 99th percentile of the receive-to-reply
                       time of requests at that priority, from the kernel trace, is at most US microseconds
Exit status: 0 all pass, 1 a rule failed, 2 the recording could not be read. No symbols are needed.

Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from xml.sax.saxutils import escape, quoteattr

from . import inversion
from .cli import load_trace
from .elfinfo import ElfCache, SymbolPath
from .profile import Report, hop_breakdown
from .sample import load
from .symbolize import Symbolizer
from .unwind import Unwinder


def request_budgets(rep: Report, budgets: dict[int, float]) -> list[tuple[str, bool, str]]:
    """Per server and request priority with a budget: the 99th percentile of receive-to-reply time (from the kernel
    trace) must be within the budget in microseconds."""
    if not budgets or not rep.cps:
        return []
    by: dict[tuple[int, int], list[float]] = {}
    for v in rep.client_idx.by_client.values():
        for r in v:
            if r.t_rep is not None and r.msg_prio in budgets:
                by.setdefault((r.server_pid, r.msg_prio), []).append((r.t_rep - r.t_rcv) * 1e6 / rep.cps)
    out = []
    for (sp, prio), us in sorted(by.items(), key=lambda kv: (rep._comm(kv[0][0]), -kv[0][1])):
        us.sort()
        p50, p99 = us[len(us) // 2], us[max(0, math.ceil(0.99 * len(us)) - 1)]   # nearest-rank percentile
        over = sum(1 for x in us if x > budgets[prio])
        out.append((f"request budget: priority-{prio} requests to {rep._comm(sp)} ({sp})", p99 <= budgets[prio],
                    f"99th percentile {p99:.0f} us (median {p50:.0f} us, worst {us[-1]:.0f} us) receive to reply; "
                    f"{over} of {len(us)} over {budgets[prio]:.0f} us; limit: 99th percentile <= {budgets[prio]:.0f} us"))
    return out


def rules(rep: Report, trace: list[dict], max_inv: float, max_lock: float | None) -> list[tuple[str, bool, str]]:
    out = []
    summ = [r for r in trace if r.get("type") == "qjoin_summary"]
    lost = rep.stats.trace_dropped
    out.append(("trace complete", bool(summ) and not lost,
                "qjoin finished, no kernel-trace buffers lost" if summ and not lost else
                f"qjoin summary {'present' if summ else 'missing'}, {lost} kernel-trace buffers lost"))
    for lv in sorted(inversion.ledger(rep).values(), key=lambda v: (v.comm, v.server, -v.prio)):
        share = lv.inv_time / lv.time if lv.time else 0.0
        lows = ", ".join(str(p) for p in sorted(lv.holder_prios)) or "-"
        out.append((f"waits behind lower priority: priority-{lv.prio} requests to {lv.comm} ({lv.server})", share <= max_inv,
                    f"{100 * share:.1f} % of their time waiting for a lock while one other thread served a "
                    f"lower-priority request (priority {lows}); {lv.inv_requests} of {lv.requests} requests; "
                    f"limit {100 * max_inv:.1f} %"))
    if max_lock is not None:
        for pid, d in sorted(hop_breakdown(rep).items(), key=lambda kv: kv[1]["comm"]):
            if not d["held"]:
                continue
            share = d["parts"].get("lock", 0) / d["held"]
            out.append((f"lock share: {d['comm']} ({pid})", share <= max_lock,
                        f"{100 * share:.1f} % of request time waiting for a lock; limit {100 * max_lock:.1f} %"))
    return out


def junit(results: list[tuple[str, bool, str]], name: str) -> str:
    fails = sum(1 for _, ok, _ in results if not ok)
    cases = []
    for rule, ok, detail in results:
        body = "" if ok else f"<failure message={quoteattr(detail)}>{escape(detail)}</failure>"
        cases.append(f'  <testcase classname="qperf.check" name={quoteattr(rule)}>{body}</testcase>')
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name={quoteattr(name)} tests="{len(results)}" '
            f'failures="{fails}">\n' + "\n".join(cases) + "\n</testsuite>\n")


def markdown(results: list[tuple[str, bool, str]], name: str) -> str:
    fails = sum(1 for _, ok, _ in results if not ok)
    head = f"### qperf check {name}: " + ("**FAIL**" if fails else "**PASS**") + f" ({len(results) - fails} passed, {fails} failed)\n\n"
    rows = ["| | Rule | Result |", "|---|---|---|"]
    for rule, ok, detail in results:
        rows.append(f"| {'PASS' if ok else '**FAIL**'} | {rule} | {detail.replace('|', '/')} |")
    return head + "\n".join(rows) + "\n\n"


def cmd_check(a: argparse.Namespace) -> int:
    s, j = os.path.join(a.dir, "samples.jsonl"), os.path.join(a.dir, "join.jsonl")
    if not os.path.isfile(s) or not os.path.isfile(j):
        print(f"qperf: {a.dir} needs samples.jsonl and join.jsonl (from qperf record --keep)", file=sys.stderr)
        return 2
    try:
        prof, trace = load(s), load_trace(j)
    except (OSError, ValueError) as e:
        print(f"qperf: {a.dir}: {e}", file=sys.stderr)
        return 2
    cache = ElfCache(SymbolPath([], []))
    rep = Report(prof, trace, Unwinder(cache, prof.arch), Symbolizer(cache), view="wall")
    results = rules(rep, trace, a.max_behind_lower, a.max_lock_share) + request_budgets(rep, dict(a.max_request_us or []))
    for rule, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {rule}: {detail}")
    fails = sum(1 for _, ok, _ in results if not ok)
    print(f"qperf check: {len(results) - fails} passed, {fails} failed")
    name = os.path.basename(os.path.abspath(a.dir))
    if a.junit:
        with open(a.junit, "w", encoding="utf-8") as fh:
            fh.write(junit(results, f"qperf check {name}"))
    md = a.markdown or os.environ.get("GITHUB_STEP_SUMMARY")   # in GitHub Actions: the job's summary page
    if md:
        with open(md, "a", encoding="utf-8") as fh:
            fh.write(markdown(results, name))
    return 1 if fails else 0


def _budget(v: str) -> tuple[int, float]:
    try:
        p, us = v.split("=")
        return int(p), float(us)
    except ValueError:
        raise argparse.ArgumentTypeError("PRIO=MICROSECONDS, e.g. 30=5000")


def _share(v: str) -> float:
    f = float(v)
    if not 0.0 <= f <= 1.0:
        raise argparse.ArgumentTypeError("a share between 0 and 1, e.g. 0.05")
    return f


def add_parser(sub) -> None:
    c = sub.add_parser("check", help="pass/fail rules over a saved recording (exit status, JUnit XML for CI)")
    c.add_argument("dir", help="directory with samples.jsonl and join.jsonl (qperf record --keep DIR)")
    c.add_argument("--max-behind-lower", type=_share, default=0.01,
                   help="largest share of a priority level's request time spent waiting for a lock while the same "
                        "server served a lower-priority request (default 0.01)")
    c.add_argument("--max-lock-share", type=_share, help="also fail a server whose requests spend more than this "
                                                         "share waiting for a lock")
    c.add_argument("--max-request-us", type=_budget, action="append", metavar="PRIO=US",
                   help="per server: the 99th percentile of the receive-to-reply time of requests at priority PRIO must "
                        "be at most US microseconds (repeatable), e.g. --max-request-us 30=5000")
    c.add_argument("--junit", help="write the results as JUnit XML (for CI test reports)")
    c.add_argument("--markdown", help="append the results as a Markdown table to this file (default in GitHub "
                                      "Actions: the job summary, $GITHUB_STEP_SUMMARY)")
    c.set_defaults(func=cmd_check)
