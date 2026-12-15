"""qperf command line.

  qperf record --target root@HOST[:PORT] -p NAMES -d SECONDS --bin DIR --sysroot DIR -o report.html
  qperf report samples.jsonl [--trace join.jsonl] --sysroot DIR [--symdir DIR] [--html out.html] [--folded out.folded]
  qperf check DIR [--max-behind-lower F] [--max-lock-share F] [--junit out.xml]

Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import argparse
import json
import sys

from . import inversion, output
from .elfinfo import ElfCache, SymbolPath
from .profile import Report, findings, hop_breakdown, request_timelines, thread_cpu_table
from .sample import load
from .symbolize import Symbolizer
from .unwind import Unwinder


def load_trace(path: str | None) -> list[dict]:
    if not path:
        return []
    out, pending = [], None   # read as a stream; only the last line may be cut
    with open(path, encoding="utf-8", errors="replace") as f:   # a cut UTF-8 name must not make the file unreadable
        for i, ln in enumerate(f, 1):
            ln = ln.strip()
            if not ln:
                continue
            if pending:
                raise SystemExit(f"qperf: {path}: line {pending} is not valid JSON; the file is damaged (was the target out of space?)")
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                pending = i
    if pending:
        print(f"qperf: warning: the last line of {path} is incomplete and was skipped", file=sys.stderr)
    if not any(r.get("type") == "qjoin_summary" for r in out):
        print(f"qperf: warning: {path} has no summary record: qjoin did not finish, the join is incomplete", file=sys.stderr)
    return out


def cmd_report(a: argparse.Namespace) -> int:
    try:
        prof = load(a.samples)
    except (OSError, ValueError) as e:
        raise SystemExit(f"qperf: {a.samples}: {e}")
    # host paths (a binary at the very path the target used) only when asked for: a recording cannot switch it on
    cache = ElfCache(SymbolPath(a.sysroot or [], a.symdir or [], allow_host=a.host_paths))
    for maps in prof.maps.values():
        for m in maps:
            cache.expect(m.path, m.build_id)
    rep = Report(prof, load_trace(a.trace), Unwinder(cache, prof.arch), Symbolizer(cache, show_offsets=a.offsets),
                 view=a.view, collapse_system=a.collapse_system, split_threads=a.split_threads)
    paths = rep.paths()
    bd = hop_breakdown(rep) if a.trace else {}
    fs = (findings(rep, bd) + inversion.findings(rep)) if a.trace else []
    if a.folded:
        output.write(a.folded, output.folded(paths))
    if a.html:
        procs = ", ".join(f"{c} ({p})" for p, c in sorted(prof.comms.items()))
        meta = (f"view: {a.view} · processes: {procs} · rate {prof.meta.get('hz', '?')} Hz · "
                f"sampler {prof.meta.get('source', '?')} · on-CPU from {rep.stats.oncpu_source}")
        output.write(a.html, output.html_report(paths, rep.stats, a.title, meta, thread_cpu_table(rep) if a.trace else None,
                                                timelines=request_timelines(rep, a.timelines) if a.trace else None,
                                                cps=prof.meta.get("cycles_per_sec") or 0, fs=fs, bd=bd))
    sys.stdout.write(output.summary(paths, rep.stats, a.top))
    for f in fs:
        sys.stdout.write(f"FINDING: {f}\n")
    for tp, (host, have, want) in sorted(cache.mismatched.items()):
        sys.stdout.write(f"WARNING: {host} is not the binary that ran as {tp} (build-id {have}, target {want}); its frames are unnamed\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="qperf")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report", help="unwind, symbolise, join and render samples")
    r.add_argument("samples", help="qps output (JSON Lines)")
    r.add_argument("--trace", help="qjoin output (JSON Lines): exact join and on-CPU time from the kernel trace")
    r.add_argument("--sysroot", action="append", help="host directory mirroring target paths (repeatable)")
    r.add_argument("--symdir", action="append", help="directory with .sym debug files (repeatable)")
    r.add_argument("--html", help="write the HTML report")
    r.add_argument("--folded", help="write folded stacks (for flamegraph.pl / inferno)")
    r.add_argument("--title", default="qperf report")
    r.add_argument("--view", choices=["oncpu", "wall"], default="oncpu",
                   help="oncpu: threads on a CPU, server work under the client that caused it (default); "
                        "wall: every thread, blocked time followed into the server thread")
    r.add_argument("--collapse-system", action="store_true", help="fold system library and boot-image code into one box")
    r.add_argument("--split-threads", action="store_true", help="one root per client thread, with its priority")
    r.add_argument("--offsets", action="store_true", help="show function+offset")
    r.add_argument("--top", type=int, default=15)
    r.add_argument("--timelines", type=int, default=5, help="number of slowest requests drawn as timelines (default 5)")
    r.add_argument("--host-paths", action="store_true",
                   help="also look for binaries at the recorded target paths on this host (for recordings made on this host)")
    r.set_defaults(func=cmd_report)
    from .record import add_parser as add_record
    from .check import add_parser as add_check
    from .diff import add_parser as add_diff
    from .mcp import add_parser as add_mcp
    add_mcp(sub)
    add_diff(sub)
    add_record(sub)
    add_check(sub)
    a = p.parse_args(argv)
    try:
        return a.func(a)
    except (KeyError, TypeError, ValueError) as e:   # a damaged recording: one line, not a traceback
        raise SystemExit(f"qperf: damaged input: {e!r}")


if __name__ == "__main__":
    raise SystemExit(main())
