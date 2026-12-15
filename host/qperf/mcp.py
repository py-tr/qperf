"""qperf mcp: a Model Context Protocol server (stdio, JSON-RPC 2.0) so a coding agent can query qperf results.

  ./qperf mcp            (the agent starts this command; configure it as a stdio MCP server)

Tools (all read saved results; nothing touches a target):
  qperf_summary         summary, findings and the per-server time breakdown of one recording
  qperf_slowest         the slowest requests, each as per-thread rows: time held, and how it was spent
  qperf_top_stacks      the heaviest call paths (folded), on-CPU or wall-clock view
  qperf_check           the CI rules of `qperf check` (PASS/FAIL per rule), e.g. before proposing or after a fix

A recording is a qps samples file plus the qjoin file, as written by `qperf record --keep DIR`
(DIR/samples.jsonl, DIR/join.jsonl). Answers are plain text built from the same code as `qperf report`.

Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import io
import json
import os
import sys
from collections import Counter

from . import __version__, output
from .cli import load_trace
from .elfinfo import ElfCache, SymbolPath
from .profile import Report, findings, hop_breakdown, request_timelines
from . import inversion
from .sample import load
from .symbolize import Symbolizer
from .unwind import Unwinder

PROTOCOL = "2025-03-26"
SUPPORTED = ("2025-06-18", "2025-03-26", "2024-11-05")   # protocol versions this server can speak

_COMMON = {
    "dir": {"type": "string", "description": "directory with samples.jsonl and join.jsonl (from qperf record --keep)"},
    "sysroot": {"type": "array", "items": {"type": "string"},
                "description": "host directories mirroring target paths, for function names (optional)"},
}
TOOLS = [
    {"name": "qperf_summary", "description": "Summary, findings and per-server time breakdown of a qperf recording "
     "(QNX 8.0): where requests spent their time (running, waiting for a lock, for a CPU, on the next server).",
     "inputSchema": {"type": "object", "properties": dict(_COMMON), "required": ["dir"]}},
    {"name": "qperf_slowest", "description": "The slowest requests in a qperf recording: for each, the threads involved "
     "across processes (client, server pool thread, next server) and how each spent its time.",
     "inputSchema": {"type": "object", "properties": {**_COMMON, "n": {"type": "integer", "default": 5}},
                     "required": ["dir"]}},
    {"name": "qperf_top_stacks", "description": "The heaviest call paths of a qperf recording, with message seams "
     "naming the server thread that served each request.",
     "inputSchema": {"type": "object", "properties": {**_COMMON, "n": {"type": "integer", "default": 10},
                                                      "view": {"type": "string", "enum": ["oncpu", "wall"], "default": "oncpu"}},
                     "required": ["dir"]}},
    {"name": "qperf_check", "description": "The pass/fail rules of `qperf check` over a qperf recording, as in CI: "
     "urgent requests must not wait behind lower-priority ones; optional lock-share limit and per-priority latency "
     "budgets. Answers PASS or FAIL per rule and the overall verdict.",
     "inputSchema": {"type": "object", "properties": {
         "dir": _COMMON["dir"],
         "max_behind_lower": {"type": "number", "default": 0.01, "description": "largest share (0-1) of a priority "
                              "level's request time waiting for a lock while a lower-priority request was served"},
         "max_lock_share": {"type": "number", "description": "optional: largest share (0-1) of request time waiting for a lock"},
         "max_request_us": {"type": "object", "additionalProperties": {"type": "number"},
                            "description": "optional: per request priority, e.g. {\"30\": 3000}: 99th percentile of "
                                           "receive-to-reply time in microseconds"}},
         "required": ["dir"]}},
]


_LOADED: dict = {}   # the last recording read: (dir, file times) -> (profile, trace); one entry, an agent asks in turns


def _load(d: str):
    s, j = os.path.join(d, "samples.jsonl"), os.path.join(d, "join.jsonl")
    key = (os.path.abspath(d), os.path.getmtime(s), os.path.getmtime(j) if os.path.exists(j) else None)
    if key not in _LOADED:
        _LOADED.clear()
        prof, trace = load(s), load_trace(j) if os.path.exists(j) else []
        warn = []   # the data-quality warnings the command line prints to stderr, kept for every answer
        if prof.truncated:
            warn.append("the last line of samples.jsonl was cut (the sampler was stopped or the disk was full)")
        if os.path.exists(j) and not any(r.get("type") == "qjoin_summary" for r in trace):
            warn.append("join.jsonl has no summary record: qjoin did not finish, the join is incomplete")
        _LOADED[key] = (prof, trace, warn)
    return _LOADED[key]


def _report(args: dict, view: str = "oncpu", paths: bool = True) -> Report:
    prof, trace, warn = _load(args["dir"])
    roots = list(args.get("sysroot") or [])
    if os.environ.get("QNX_TARGET"):
        # the SDP's system libraries for the recording's architecture
        roots.append(os.path.join(os.environ["QNX_TARGET"], {"aarch64": "aarch64le"}.get(prof.arch, prof.arch)))
    cache = ElfCache(SymbolPath(roots, []))
    for maps in prof.maps.values():
        for m in maps:
            cache.expect(m.path, m.build_id)
    rep = Report(prof, trace, Unwinder(cache, prof.arch), Symbolizer(cache), view=view, collapse_system=True)
    rep._paths = rep.paths() if paths else []   # a fresh Report each call: its statistics start at zero
    rep._warn = list(warn)
    return rep


def _warnings(rep: Report) -> str:
    """WARNING lines for an answer: data quality, and host binaries refused because they are not the ones that ran."""
    w = list(getattr(rep, "_warn", []))
    for tp, (host, have, want) in rep.unw.cache.mismatched.items():
        w.append(f"{tp}: host file {host} is not the binary that ran ({have} != {want}); its frames are unnamed")
    return "".join(f"WARNING: {x}\n" for x in w)


def tool_summary(args: dict) -> str:
    rep = _report(args)
    bd = hop_breakdown(rep)
    out = io.StringIO()
    out.write(output.summary(rep._paths, rep.stats, 10))
    out.write(_warnings(rep))
    for f in findings(rep, bd) + inversion.findings(rep):
        out.write(f"FINDING: {f}\n")
    us = 1e6 / rep.cps if rep.cps else 0
    for pid, d in sorted(bd.items(), key=lambda kv: -kv[1]["held"]):
        durs = sorted(d["durs"])
        parts = ", ".join(f"{k} {100 * v / d['held']:.0f} %" for k, v in d["parts"].most_common()) if d["held"] else "-"
        out.write(f"server {d['comm']} ({pid}): {d['n']} requests, median {durs[len(durs) // 2] * us:.0f} us; {parts}\n")
    return out.getvalue()


def tool_slowest(args: dict) -> str:
    rep = _report(args, paths=False)   # timelines need no flame-graph paths (the costly full unwind)
    us = 1e6 / rep.cps if rep.cps else 0
    out = io.StringIO()
    for i, t in enumerate(request_timelines(rep, int(args.get("n", 5))), 1):
        out.write(f"{i}. request from {t['client']}: {(t['t1'] - t['t0']) * us:.0f} us\n")
        for row in t["rows"]:
            held = sum(b - a for a, b, _ in row["bars"])
            ran = sum(max(0, min(b, bb) - max(a, ba)) for a, b in row["runs"] for ba, bb, _ in row["bars"])
            gaps = Counter()
            for a, b, st in row["gaps"]:
                for ba, bb, _ in row["bars"]:
                    lo, hi = max(a, ba), min(b, bb)
                    if hi > lo:
                        gaps[output.GAP_GROUP.get(st, st.lower())] += hi - lo
            seams = "; ".join(s for _, _, s in row["bars"])
            detail = ", ".join(f"{k} {v * us:.0f} us" for k, v in gaps.most_common())
            out.write(f"   {row['comm']} tid {row['tid']}: " + (f"held {held * us:.0f} us, ran {ran * us:.0f} us"
                      + (f", {detail}" if detail else "") + f" {seams}" if row["bars"] else "client") + "\n")
    return _warnings(rep) + (out.getvalue() or "no requests with a reply in this recording (was it recorded with the kernel trace?)\n")


def tool_top_stacks(args: dict) -> str:
    rep = _report(args, view=args.get("view", "oncpu"))
    folded = output.folded(rep._paths).splitlines()
    rows = sorted(((int(ln.rpartition(" ")[2]), ln.rpartition(" ")[0]) for ln in folded), reverse=True)
    tot = sum(n for n, _ in rows) or 1
    return _warnings(rep) + "".join(f"{100 * n / tot:5.1f} %  {s.replace(';', ' -> ')}\n" for n, s in rows[: int(args.get("n", 10))])


def tool_check(args: dict) -> str:
    from .check import request_budgets, rules   # the same rules as the command line
    prof, trace, _ = _load(args["dir"])
    rep = _report(args, view="wall", paths=False)
    budgets = {int(k): float(v) for k, v in (args.get("max_request_us") or {}).items()}
    res = rules(rep, trace, float(args.get("max_behind_lower", 0.01)),
                None if args.get("max_lock_share") is None else float(args["max_lock_share"])) + request_budgets(rep, budgets)
    fails = sum(1 for _, ok, _ in res if not ok)
    lines = "".join(f"{'PASS' if ok else 'FAIL'}  {rule}: {detail}\n" for rule, ok, detail in res)
    return _warnings(rep) + lines + f"verdict: {'FAIL' if fails else 'PASS'} ({len(res) - fails} passed, {fails} failed)\n"


HANDLERS = {"qperf_summary": tool_summary, "qperf_slowest": tool_slowest, "qperf_top_stacks": tool_top_stacks,
            "qperf_check": tool_check}


def handle(msg) -> dict | None:
    if not isinstance(msg, dict):       # a JSON array, number or string is not a request
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:                     # a notification (e.g. notifications/initialized): never an answer
        return None
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "params must be an object"}}
    if method == "initialize":
        v = params.get("protocolVersion")
        result = {"protocolVersion": v if v in SUPPORTED else SUPPORTED[0], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "qperf", "version": __version__}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        fn = HANDLERS.get(name) if isinstance(name, str) else None
        if fn is None:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {params.get('name')}"}}
        try:
            result = {"content": [{"type": "text", "text": fn(params.get("arguments") or {})}], "isError": False}
        except (Exception, SystemExit) as e:   # report tool errors (also a damaged recording) instead of dying
            result = {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _answer(line: str):
    """One input line: a request, a notification or a batch (a JSON array); never raises."""
    try:
        msg = json.loads(line)
    except (json.JSONDecodeError, RecursionError):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
    try:
        if isinstance(msg, list) and msg:   # a batch: answer each request, skip notifications
            out = [r for r in (handle(m) for m in msg) if r is not None]
            return out or None
        return handle(msg)
    except Exception:                     # anything unexpected: an error answer, never a dead server
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": "internal error"}}


def cmd_mcp(_args) -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")   # bad bytes must not end the server
    except (AttributeError, ValueError):
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        reply = _answer(line)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


def add_parser(sub) -> None:
    r = sub.add_parser("mcp", help="run a Model Context Protocol server on stdio for coding agents")
    r.set_defaults(func=cmd_mcp)
