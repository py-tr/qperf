"""qperf record: one command from the host.

  qperf record --target root@HOST[:PORT] -p NAME|PID[,NAME|PID...] [-d SECONDS] --bin DIR --sysroot DIR -o report.html

Steps:
  1. copy qps, qjoin (and libtraceparser if the target lacks it) to a work directory on the target (scp);
  2. resolve process names to pids (pidin);
  3. start a wide kernel trace (tracelogger -w) for the run, start qps on the processes, wait for both;
  4. run qjoin on the trace (exact join, on-CPU intervals), copy samples + join records back;
  5. build the report on the host (same as `qperf report`).

Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile

WORK = "/tmp/qperf"        # binaries
DATA = "/dev/shmem"        # trace and output files: RAM, so a small disk does not cut them


class Target:
    def __init__(self, spec: str, key: str | None, verbose: bool = False, extra: list[str] | None = None):
        user_host, _, port = spec.rpartition(":") if spec.count(":") == 1 else (spec, "", "")
        self.dest = user_host or spec
        self.port = port or "22"
        self.opts = ["-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        if key:
            self.opts += ["-i", key]
        for o in extra or []:
            self.opts += ["-o", o]
        self.verbose = verbose

    def ssh(self, cmd: str, check: bool = True, timeout: int = 60) -> subprocess.CompletedProcess:
        """Run cmd on the target. A wall-clock timeout, not keep-alives: a target busy with a recording may not
        answer keep-alives, but one that stops answering altogether must not hang the host forever."""
        if self.verbose:
            print(f"[target] {cmd}", file=sys.stderr)
        try:
            r = subprocess.run(["ssh", "-p", self.port, *self.opts, self.dest, cmd], capture_output=True, text=True,
                               timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"the target stopped answering ({timeout} s): {cmd[:80]}") from None
        if check and r.returncode != 0:
            raise RuntimeError(f"on target: {cmd}\nexit {r.returncode}\n{r.stdout}{r.stderr}")
        return r

    def put(self, local: str, remote: str) -> None:
        subprocess.run(["scp", "-q", "-P", self.port, *self.opts, local, f"{self.dest}:{remote}"], check=True, timeout=300)

    def get(self, remote: str, local: str) -> None:
        subprocess.run(["scp", "-q", "-P", self.port, *self.opts, f"{self.dest}:{remote}", local], check=True, timeout=600)


def resolve_pids(t: Target, names: list[str]) -> list[tuple[int, str]]:
    out = t.ssh("pidin -f an").stdout.splitlines()
    procs = []
    for ln in out[1:]:
        f = ln.split(None, 1)
        if len(f) == 2 and f[0].isdigit():
            procs.append((int(f[0]), os.path.basename(f[1].strip())))
    res = []
    for n in names:
        if n.isdigit():
            res.append((int(n), next((c for p, c in procs if p == int(n)), n)))
            continue
        hits = [(p, c) for p, c in procs if c == n]
        if not hits:
            raise RuntimeError(f"no process named {n!r} on the target")
        res.extend(hits)
    return res


def _preflight(a: argparse.Namespace) -> str:
    """Check the local files before touching the target; returns the libtraceparser path to copy (or "")."""
    for exe in ("qps", "qjoin"):
        p = os.path.join(a.bin, exe)
        if not os.path.isfile(p):
            raise SystemExit(f"qperf: {p} not found: build the target programs first (make) and pass --bin")
    tp = a.traceparser
    if not a.no_trace and not os.path.isfile(tp):
        raise SystemExit(f"qperf: {tp} not found: pass --traceparser, or set QNX_TARGET (source qnxsdp-env.sh)")
    return tp


def _setup(a: argparse.Namespace):
    """Connect, resolve names, copy qps/qjoin (and libtraceparser) to the target."""
    tp = _preflight(a)
    t = Target(a.target, a.key, a.verbose, a.ssh_option)
    names = [x for x in a.pid.split(",") if x]
    procs = resolve_pids(t, names)
    pids = ",".join(str(p) for p, _ in procs)
    w = shlex.quote(a.workdir)
    # a fresh work directory created by us: nothing left from an earlier run or planted by another user survives
    # (no -p, so a directory re-created in between makes mkdir fail and the run stop)
    t.ssh(f"rm -rf {w} && mkdir -m 755 {w} && mkdir -m 755 {w}/lib")
    for exe in ("qps", "qjoin"):
        t.put(os.path.join(a.bin, exe), f"{a.workdir}/{exe}")
    t.ssh(f"chmod 755 {w}/qps {w}/qjoin")
    machine = t.ssh("uname -m", check=False).stdout.strip().lower()
    if "aarch64" in machine and "/x86_64/" in tp:   # an aarch64 target: use the SDP's aarch64 library
        tp = tp.replace("/x86_64/", "/aarch64le/")
    if not a.no_trace:   # small; copied every time so the target needs nothing installed
        t.put(tp, f"{a.workdir}/lib/libtraceparser.so.1")
    return t, procs, pids


def _capture(t: Target, a: argparse.Namespace, pids: str, duration: int):
    """One recording window on the target: trace + qps + qjoin, files left in RAM.
    Returns (ok, stdout, stderr, S, J, meta line of the samples file)."""
    trace = not a.no_trace
    w = shlex.quote(a.workdir)
    K, S, J = f"{DATA}/qperf-t.kev", f"{DATA}/qperf-s.jsonl", f"{DATA}/qperf-j.jsonl"
    # the three files in RAM are created here, new and private (mode 600); if another user created one of these
    # names first, noclobber refuses it and the run stops instead of writing into that user's file
    script = [f"cd {w}", "umask 077", f"rm -f {K} {S} {J} qps.err qjoin.err",
              f"set -C; : > {S} && : > {J} && : > {K} || {{ echo QPS_RC=9; exit 9; }}; set +C"]
    qps_pre, tl_pre = "", "on -p 60"
    if a.as_user is not None:
        # least privilege: qps and tracelogger run as the target's uid with only the abilities they need, each
        # limited to that uid (an unlimited xprocess_* ability would let them read every process, root included)
        u = a.as_user
        ab = " ".join(f"-A nonroot,allow,inherit,{x}:{u}-{u}" for x in ("xprocess_query", "xprocess_mem_read", "xprocess_debug"))
        ab += " -A nonroot,allow,inherit," + a.signal_ability.format(uid=u)
        qps_pre = f"on -u {u}:{u} {ab} "
        tl_pre = f"on -u {u}:{u} -A nonroot,allow,inherit,trace"
        # only the three output files (in RAM, outside the work directory) belong to the user; the work directory, from
        # which root later runs qjoin with its library, stays writable by root only
        script.append(f"chown {u}:{u} {S} {J} {K}")
    if trace:
        script.append(f"{tl_pre} tracelogger -w -k 64 -b 256 -s {duration + 2} -f {K} > tl.out 2>&1 & TL=$!; sleep 1")
    extra = (f" --cpu {a.cpu}" if a.cpu is not None else "") + (f" --prio {a.prio}" if a.prio is not None else "")
    script.append(f"{qps_pre}./qps -p {pids} -r {a.rate} -d {duration} -s {a.stack}{extra} -o {S} 2> qps.err; echo QPS_RC=$?")
    if trace:
        qjoin_pre = f"on -u {a.as_user}:{a.as_user} " if a.as_user is not None else ""
        script += ["wait $TL",
                   f"LD_LIBRARY_PATH={w}/lib:$LD_LIBRARY_PATH {qjoin_pre}./qjoin -p {pids} -S -o {J} {K} 2> qjoin.err; echo QJOIN_RC=$?",
                   f"rm -f {K}"]
    # the error output and the samples file's first line come back in the same connection (fewer ssh round trips)
    script += ["echo QPERF-ERR", "cat qps.err qjoin.err 2>/dev/null", "echo QPERF-HEAD", f"head -1 {S}"]
    r = t.ssh("; ".join(script), check=False, timeout=duration + 120)
    out, _, rest = r.stdout.partition("QPERF-ERR\n")
    err, _, head = rest.partition("QPERF-HEAD\n")
    return "QPS_RC=0" in out, out, err, S, J, head.strip()


def _render(t: Target, a: argparse.Namespace, out: str, err: str, S: str, J: str, title: str) -> int:
    """Copy one window's files back, free the target's RAM, and write the report."""
    trace = not a.no_trace
    d = a.keep or tempfile.mkdtemp(prefix="qperf-")
    os.makedirs(d, exist_ok=True)
    t.get(S, os.path.join(d, "samples.jsonl"))
    if trace:
        if "QJOIN_RC=0" not in out:
            print(f"qperf: warning: qjoin reported a problem (dropped trace buffers?):\n{err}", file=sys.stderr)
        t.get(J, os.path.join(d, "join.jsonl"))
    t.ssh(f"rm -f {S} {J}", check=False)   # free the RAM on the target
    from .cli import main as cli_main
    argv = ["report", os.path.join(d, "samples.jsonl"), "--html", a.output, "--title", title]
    if trace:
        argv += ["--trace", os.path.join(d, "join.jsonl")]
    for s in a.sysroot or []:
        argv += ["--sysroot", s]
    for s in a.symdir or []:
        argv += ["--symdir", s]
    if a.collapse_system:
        argv.append("--collapse-system")
    if a.folded:
        argv += ["--folded", a.folded]
    rc = cli_main(argv)
    print(f"qperf: report written to {a.output} (raw files in {d})", file=sys.stderr)
    return rc


def _qps_result(err: str) -> str:
    result = next((ln for ln in err.splitlines() if ln.startswith("QPS-RESULT")), "")
    drops = next((int(x.split("=")[1]) for x in result.split() if x.startswith("ring_drops=")), 0)
    if drops:
        print(f"qperf: warning: {drops} samples were dropped because the writer fell behind; lower --rate or --stack", file=sys.stderr)
    return result


def _friendly(fn):
    """Target and connection problems end in one line, not a Python traceback."""
    def run(a: argparse.Namespace) -> int:
        try:
            return fn(a)
        except (RuntimeError, OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            print(f"qperf: {e}", file=sys.stderr)
            return 1
    return run


@_friendly
def cmd_record(a: argparse.Namespace) -> int:
    t, procs, pids = _setup(a)
    print(f"qperf: sampling {', '.join(f'{c} ({p})' for p, c in procs)} for {a.duration} s", file=sys.stderr)
    ok, out, err, S, J, _head = _capture(t, a, pids, a.duration)
    print(_qps_result(err)[:400], file=sys.stderr)
    if not ok:
        print(f"qperf: qps failed on the target:\n{err}", file=sys.stderr)
        return 1
    return _render(t, a, out, err, S, J, a.title or f"qperf: {a.pid}")


@_friendly
def cmd_watch(a: argparse.Namespace) -> int:
    """Record short windows until one contains a request slower than --threshold-us; keep and report that window.
    Windows without a slow request are deleted on the target, so this can run for a long time."""
    if a.no_trace:
        print("qperf: watch needs the kernel trace (it decides from the requests in it)", file=sys.stderr)
        return 2
    t, procs, pids = _setup(a)
    print(f"qperf: watching {', '.join(f'{c} ({p})' for p, c in procs)} in {a.window} s windows for a request "
          f"slower than {a.threshold_us} us (at most {a.max_windows} windows)", file=sys.stderr)
    S = J = ""
    for i in range(1, a.max_windows + 1):
        ok, out, err, S, J, head = _capture(t, a, pids, a.window)
        if not ok:
            print(f"qperf: qps failed on the target:\n{err}", file=sys.stderr)
            return 1
        cps = 0
        try:
            cps = json.loads(head).get("cycles_per_sec", 0)
        except (json.JSONDecodeError, ValueError, AttributeError):
            pass
        mx = next((ln for ln in err.splitlines() if ln.startswith("QJOIN-MAX")), "")
        if not mx:
            print(f"qperf: the kernel trace or qjoin failed in window {i}, so slow requests cannot be found:\n{err}", file=sys.stderr)
            return 1
        f = dict(kv.split("=", 1) for kv in mx.split()[1:]) if mx else {}
        us = int(f.get("max_service_cycles", 0)) * 1e6 / cps if cps else 0
        print(f"qperf: window {i}: slowest request {us:.0f} us (server pid {f.get('server_pid', '?')} tid "
              f"{f.get('server_tid', '?')}, client pid {f.get('client_pid', '?')} tid {f.get('client_tid', '?')})", file=sys.stderr)
        if us >= a.threshold_us:
            print(f"qperf: window {i} has a request over {a.threshold_us} us: keeping it", file=sys.stderr)
            return _render(t, a, out, err, S, J, a.title or f"qperf watch: request of {us:.0f} us ({a.pid})")
        # the next window's script removes these files itself; only the last window's are removed below
    if S:
        t.ssh(f"rm -f {S} {J}", check=False)
    print(f"qperf: no request over {a.threshold_us} us in {a.max_windows} windows", file=sys.stderr)
    return 3


def _positive(v: str) -> int:
    n = int(v)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1 second (0 would sample until the target runs out of memory)")
    return n


def _common(r) -> None:
    r.add_argument("--target", required=True, help="user@host[:port] of the QNX target (ssh)")
    r.add_argument("--key", help="ssh private key")
    r.add_argument("--ssh-option", action="append", help="extra ssh -o option (repeatable)")
    r.add_argument("-p", "--pid", required=True, help="process names or pids, comma separated")
    r.add_argument("--as-user", type=int, help="run qps and tracelogger as this uid with uid-limited abilities (non-root)")
    r.add_argument("--signal-ability", default=os.environ.get("QPERF_SIGNAL_AB", "signal:23-25"),
                   help="ability for hold mode with --as-user: SIGSTOP..SIGCONT (23-25); {uid} is replaced")
    r.add_argument("-r", "--rate", type=int, default=100)
    r.add_argument("-s", "--stack", type=int, default=8192)
    r.add_argument("--cpu", type=int, help="run qps on this CPU only (recommended: a CPU your real-time threads do not use)")
    r.add_argument("--prio", type=int, help="qps SCHED_FIFO priority (default: one above the highest sampled thread, at most 30)")
    r.add_argument("--bin", required=True, help="host directory with the target builds of qps and qjoin")
    r.add_argument("--traceparser", default=os.path.join(os.environ.get("QNX_TARGET", ""), "x86_64/usr/lib/libtraceparser.so.1"),
                   help="target build of libtraceparser.so.1 (copied with qjoin)")
    r.add_argument("--no-trace", action="store_true", help="no kernel trace: no exact join, on-CPU from the sampler only")
    r.add_argument("--sysroot", action="append")
    r.add_argument("--symdir", action="append")
    r.add_argument("--collapse-system", action="store_true")
    r.add_argument("-o", "--output", default="qperf-report.html")
    r.add_argument("--folded")
    r.add_argument("--title")
    r.add_argument("--keep", help="keep the raw files in this directory")
    r.add_argument("--workdir", default=WORK,
                   help=f"directory on the target for qps and qjoin (default {WORK}; it is deleted and created again; "
                        "it must allow running programs)")
    r.add_argument("-v", "--verbose", action="store_true")


def add_parser(sub) -> None:
    r = sub.add_parser("record", help="sample processes on a QNX target over ssh and write the report")
    _common(r)
    r.add_argument("-d", "--duration", type=_positive, default=10, help="seconds to record (default 10)")
    r.set_defaults(func=cmd_record)
    w = sub.add_parser("watch", help="record short windows until a request is slower than a threshold; keep that one")
    _common(w)
    w.add_argument("--threshold-us", type=float, required=True, help="keep the first window with a request at least this slow")
    w.add_argument("--window", type=_positive, default=5, help="seconds per window (default 5)")
    w.add_argument("--max-windows", type=int, default=60, help="give up after this many windows (default 60)")
    w.set_defaults(func=cmd_watch)
