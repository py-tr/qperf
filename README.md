# qperf

[![host tests](https://github.com/py-tr/qperf/actions/workflows/host-tests.yml/badge.svg)](https://github.com/py-tr/qperf/actions/workflows/host-tests.yml)
[![Try it in GitHub Codespaces, no QNX needed](https://github.com/codespaces/badge.svg)](https://codespaces.new/py-tr/qperf)

**When a request is late on QNX, qperf shows which thread in which other process had it, and what that thread was
waiting for.**

A sampling profiler I built for QNX OS 8.0. It follows a blocked client's stack into the server thread that
received its message, across processes, without changing or rebuilding the profiled programs.

[Film](https://py-tr.github.io/qperf/#video) · [Site](https://py-tr.github.io/qperf/) ·
[Live report](https://py-tr.github.io/qperf/sample-report.html) · [Codelab (30 min)](docs/walkthrough.md) ·
[Review in 5 minutes → JUDGES.md](JUDGES.md) · [Slides](https://py-tr.github.io/qperf/slides.html)

| 3291 of 3294 | 18 of 18 | 5/5 FAIL · 5/5 PASS | 33.3 % → 0.0 % | 26 checks |
|:---:|:---:|:---:|:---:|:---:|
| priority-30 requests waited while a priority-10 request was served: 50 % of their time | hop checks against the servers' own logs: join 100 %, 0 samples on a wrong thread | `qperf check` on fresh recordings: planted lock mistake vs fixed build | `[MUTEX]` share of samples after a two-call fix (`qperf diff`) | boot QNX 8.0 on x86_64 and aarch64 (25 in the full run, the 26th on a re-run after a test-script fix); 31 unit tests |

All figures: my own demo programs, QNX OS 8.0 in QEMU, indicative; not tested on real hardware. The lock holder is
inferred: qperf names it only when there is exactly one candidate.

**Who it is for:** a camera or cockpit integrator on QNX 8.0 records a supplier's unmodified, stripped resource manager by process name in one command, sees which of its threads had the late request and why, and keeps the fix with `qperf check` on every change (on fresh recordings of my demo: the planted lock failed 5 of 5, the fix passed 5 of 5). Nothing to change in the programs: no rebuild, no instrumentation (run unchanged: my demo servers and unmodified zstd 1.6.0). **Reach, honestly:** the join applies to any server that receives with `MsgReceive` and replies with `MsgReply` before its next receive, including resource managers (deferred replies are not joined, see [LIMITS.md](LIMITS.md)); it is shown here on my demo servers in QEMU, and a third-party multi-process server is the next measurable step.

**Why now:** an open-source automotive stack on QNX (Eclipse S-CORE, issue of 14 Dec 2026) is working on how a
request's priority reaches a server's worker thread; QNX's 8.0 docs say the thread that received a message "should
not block while waiting for the data"; forum users asked for the blocked-on thread back in 2008.
[Sources](#why-it-matters).

![Same samples. Left: sampling only. Right: with the kernel event trace, each read continued into the pool thread that received it](docs/img/trace-off-on.png)

**What you see.** Three threads call `read()` on a driver process. On the left, sampling alone: three identical
waits on one process. On the right, the same samples joined with the QNX kernel event trace: each read continues
into the pool thread that received it, with that thread's priority, and all three wait for one lock. Nothing
crashed and nothing logged an error; the urgent requests were just late. The mistake in the demo starts from a
documented default (`iofunc_lock_ocb_default()` locks the attribute for each I/O message); two calls fix it, and
`qperf check` fails the build if it comes back. On code I did not write, unmodified stripped zstd 1.6.0, every
stack unwound to its thread's entry point.

## Open this first

| You have | Open | You will see |
|---|---|---|
| 30 seconds | the picture above | the same samples without and with the trace |
| 1 minute, no QNX | `./qperf diff docs/before.folded docs/after.folded` | `[MUTEX]` 33.3 % → 0.0 % printed on your own machine |
| 1 minute, no QNX or licence (or in [Codespaces](https://codespaces.new/py-tr/qperf)) | `sh check/try-without-qnx.sh` | the whole workflow on two real recordings shipped in the repo: findings, diff, the CI gate, a coding agent's query; HTML reports in `try-out/` |
| 1 minute, no QNX | `sh check/replay-ab.sh` | the CI gate on two real recordings shipped in the repo: planted lock FAIL (exit 1), fixed PASS (exit 0); it also runs in [GitHub Actions](https://github.com/py-tr/qperf/actions/workflows/host-tests.yml) on every push |
| 2 minutes | [Live report](https://py-tr.github.io/qperf/sample-report.html) | findings as sentences, slow requests as timelines, one flame graph across three processes |
| 3 minutes | [Film](https://py-tr.github.io/qperf/#video) | the find, the two-call fix, the CI rule, the sampler code |
| 5 minutes | [JUDGES.md](JUDGES.md) | each criterion with code, proof and evidence |
| 30 minutes | [Codelab](docs/walkthrough.md) | do it yourself: record, read, fix, compare, gate |
| A doubt | [A/B evidence](docs/evidence/ab-2026-12-15/README.md) · [LIMITS.md](LIMITS.md) | 5 + 5 fresh recordings; pass bands dated before the runs (check/bounds.conf); what qperf does not do |

**Runs on** QNX OS 8.0 (SDP 8.0, `qcc`), x86_64 and aarch64, QEMU · **Host** Linux, Python 3 + pyelftools ·
runs as an unprivileged user (root only starts it; checked on x86_64 and aarch64) · Apache-2.0 · [Quick start](#quick-start-host-linux-x86_64-with-qnx-sdp-80-qemukvm-python-3)

## Why it matters

**The problem.** On QNX a driver or service is a process. When a request is late, its time is spent in other
processes' threads: a resource manager's pool, then the worker it calls. `/proc` names the server process a client
waits on, not the thread that has its request, and a sampler sees every client of a busy resource manager in the
same wait. Which pool thread holds which request, at what priority, and what that thread waits for is recorded in
the kernel event trace, but not next to the stacks.

**Why a real-time system cares.** Priorities are how a QNX system keeps urgent work on time. The failure in the demo
is one that priorities alone do not fix: urgent requests waiting behind a lower-priority one, because a lock is
held across a call to another server. 3291 of 3294 priority-30 requests waited this way, for half their time,
although the holder's priority reached 30 (QNX mutexes use priority inheritance, the likely reason). Nothing
crashed and nothing logged an error; the requests were just late.

**Who has it.** Teams integrating multi-process QNX systems: a client, a resource manager or gateway, a worker pool.
That is the shape of an automotive cockpit or ADAS integration (a perception process reading frames from a camera's
resource manager), of industrial controllers and of medical-device software. qperf has run on the project's own demo
of this shape, on QEMU, not on such products. The mistake in the demo starts from a documented default: the
framework's `lock_ocb` callout locks the attribute structure for each I/O message
([`iofunc_lock_ocb_default()`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/iofunc_lock_ocb_default.html)).


**Others hit this, then and now.** An open-source automotive stack on QNX is working on this question this month,
QNX's own blog and 8.0 docs name it, developers still chase it by hand, and the forums asked for it years ago:

| Where | What they wrote | What qperf shows |
|---|---|---|
| [Eclipse S-CORE (open-source automotive stack), issue, 14 Dec 2026](https://github.com/eclipse-score/communication/issues/1828) | "The worker must receive the caller's priority explicitly; moving execution off the server dispatch thread does not by itself transfer QNX priority inheritance to the worker." | the priority of the server thread that has each request, at receive and during it, per message hop |
| [Eclipse S-CORE, issue, 10 Dec 2026](https://github.com/eclipse-score/lifecycle/issues/1382) | "QNX kernel trace events are added for time critical parts of launch manager" (for performance analysis) | timing from the kernel event trace joined with sampled stacks, without adding trace events to the code |
| [QNX blog, Sept 2026](https://qnx.software/en/blog/2026/the-ros-ecosystem) | "When latency appears, developers need to determine whether it came from an AI workload, network activity, resource contention, middleware, an application, or the operating system." | for message passing: which process and thread had the request, and whether it ran, waited for a lock, a CPU or the next server |
| [QNX 8.0 docs, resource manager thread pools](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.system.tuning/topic/networking_thread_pools.html) | "If there are too few, then requests may have to wait instead of being handled in parallel." | whether a pool really served in parallel, per request |
| [Stack Overflow, 2023](https://stackoverflow.com/questions/77430655) | on QNX's kernel trace tooling: "the results are not quite straightforward as Linux's strace." | findings in plain sentences, computed from the trace |
| [Stack Overflow, 2023](https://stackoverflow.com/questions/75729952/thread-with-highest-priority255-running-too-much-time-on-qnx-7-1) | a developer reads raw tracelogger event lists to find why a loop that takes about 10 µs "was nearly 3ms sometimes" | the trace turned into findings and timelines, joined with stacks |
| [QNX community forum, 2008](https://community.qnx.com/sf/discussion/do/listPosts/projects.core_os/discussion.newcode.topc4544) | "If the process has multiple channels/threads however it won't show which thread it's blocked on, only the PID. I think that would be a useful feature." | the server thread that received each blocked client's message |
| [QNX community forum, 2008](https://community.qnx.com/sf/go/projects.core_os/discussion.newcode.topc3369) | "What should I do to have this multitheading work simultaneously, not one after another?" (answer: while in `io_write` the attribute structure is locked, and the framework takes that lock before `io_read`) | the lock wait, the framework function, and the requests it delayed |
| [openqnx forum, 2007](https://forums.openqnx.com/t/topic/40700) | "If you might have multiple readers, you will need to unlock the attr structure with iofunc_attr_unlock() before you start waiting." | the two-call fix, verified with `qperf diff` and kept by `qperf check` |
| [openqnx forum, 2009](https://forums.openqnx.com/t/topic/6052) | "so although you get two threads, they are executed serially through io_devctl" | the same serialization, per request |
| [QNX 8.0 docs, Getting Started](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.getting_started/topic/s1_resmgr_blocking_in_resmgr.html) | "the thread that received the message from the client should not block while waiting for the data." | where a handler blocks, and for how long relative to the request |

**A Monday with qperf** (an example; **[demo]** = shown on my demo programs in QEMU, **[intended]** = the feature
exists, no published evidence). A perception integrator's `read()` from a camera resource manager is sometimes late.
The resource manager comes from another supplier: stripped binary, no source.

1. `qperf record --target root@ecu -p perception,cam_rm --as-user 1000 --keep rec/`: by process name over ssh, no
   rebuild, sampler and trace as an unprivileged user. **[demo]**
2. The report: "requests to cam_rm spent N % of their time waiting for a lock", taken in the framework function
   `_resmgr_invoke_handler`, named from QNX's own libraries, so no supplier symbols are needed. **[demo: 65 %]**
3. `qperf watch --threshold-us 5000` keeps only the recording window that contains a slow request. **[intended]**
4. One HTML report to the supplier, with the documented `lock_ocb` default and the two-call fix. **[demo]**
5. The new drop: `qperf diff` shows `[MUTEX]` 33.3 % → 0.0 %; `qperf check rec/ --junit check.xml` keeps it in CI. **[demo]**

**Where it fits.** Which question each kind of data answers:

| Question | `/proc`, `pidin` | A stack sampler alone | qperf (samples + kernel event trace) |
|---|---|---|---|
| Which process am I blocked on? | yes: REPLY-blocked, the server process | yes: the blocking call in the stack | yes, per request |
| Which server thread has my request? | lists its threads; not which serves this client | every thread's stack; not which serves which client | the thread that received the message, from the trace |
| At what priority, waiting for what? | priority and state at the snapshot | per sample | priority at receive and during the request; time split into running, lock, CPU, next server |
| Did an urgent request wait behind a lower-priority one? | not per request | not per request | per request, holder inferred (only with exactly one candidate) |
| Did my fix work, and will it stay fixed? | compare snapshots | compare two profiles | `qperf diff`, then `qperf check` in CI (exit status, JUnit XML) |

**What a team gets.**

| Step | With qperf |
|---|---|
| Find | One command records unmodified, stripped binaries by process name over ssh; no rebuild, no instrumentation, runs as an unprivileged user (root starts the tools via `on` with procmgr abilities). One self-contained HTML report to attach to a ticket. |
| Understand | The report names the server thread that has each request, its priority at receive and during the request, and why it waited: a lock (with the framework function), a CPU, or the next server. |
| Fix and verify | `qperf diff` of two recordings: `[MUTEX]` 33.3 % → 0.0 % of samples after a two-call fix. |
| Keep it fixed | `qperf check` turns "urgent requests must not wait behind lower-priority ones" and per-priority latency budgets into CI rules: exit status 1, JUnit XML, a summary table in GitHub Actions, and a reusable action (`uses: py-tr/qperf@main`). On fresh recordings: FAIL in 5 of 5 with the planted lock, PASS in 5 of 5 fixed; a 3000 µs budget for priority-30 requests also fails the planted recording and passes the fixed one. |
| Where | QNX OS 8.0 on x86_64 and aarch64; any Linux host with Python 3. |

**QNX features used:** the kernel event trace (`tracelogger`, `libtraceparser`) · synchronous message passing
(`MsgSend` / `MsgReceive` / `MsgReply`) · resource managers (`iofunc`, dispatch thread pools, the attribute lock) ·
thread priorities per message hop (`SCHED_FIFO` for the sampler) · `ThreadCtlExt` one-thread hold and procfs
(`/proc/<pid>/ctl`, `/proc/<pid>/as`) · procmgr abilities (`on -A`) for non-root use · `mkqnximage` images of
QNX OS 8.0 on x86_64 and aarch64 ([where each is used](QNX-EVIDENCE.md)).

## How it works: the engineering

```
target:  tracelogger -w ──────────────► kernel trace (.kev, RAM)
         qps (SCHED_FIFO, --cpu)    ───► samples: registers + top of stack per thread, one user trace event per round
         qjoin (libtraceparser)     ───► ipc (client → exact server thread), run intervals, cputime
host:    unwind (.eh_frame) + names (build-id checked) + exact join ─► HTML flame graph, folded stacks, summary
```

Where to read the code: `target/qps.c` (`sample_hold`, `read_into`), `target/qjoin.c` (`cb_rx`, `cb_rp`, `cb_th`),
`host/qperf/` (`profile.py`, `unwind.py`, `join.py`); the file format is in [docs/sample-format.md](docs/sample-format.md).

- **An exact join, not a guess.** [`qjoin`](target/qjoin.c) reads the kernel event trace with `libtraceparser`. It
  follows which thread runs on each CPU from the kernel's thread-state events, and turns each `MsgReceive` exit and
  `MsgReply` / `MsgError` entry into one record per message: client pid and tid, the server thread that received it,
  that thread's priority at receive and its highest during the request. The host joins each reply-blocked sample to
  the record whose receive-to-reply interval contains it. Against the demo servers' own logs: 100 % joined (gate
  ≥ 99 %), no sample joined to a wrong thread, both hops of both demos, 3 boots each.
- **One clock.** Samples carry `ClockCycles()`, the clock of the kernel trace, and each sampling round writes a user
  event (`trace_logi`) into the trace, so samples and trace events line up without conversion.
- **A sampler built for an RTOS.** [`qps`](target/qps.c) holds one thread at a time (`ThreadCtlExt`,
  `_NTO_TCTL_ONE_THREAD_HOLD`), waits until it has left its CPU, copies registers and the top of its stack through
  procfs, and releases it. Nothing is printed or allocated while a thread is held (a preallocated ring; a writer
  thread at the original priority). It runs `SCHED_FIFO` one above the sampled threads (capped at 30), memory
  locked (`mlockall`), optionally pinned to a CPU. The held thread is recorded before each hold, so a fatal signal
  in `qps` releases it; after a `SIGKILL`, `qps --release` frees it (checked: none left held).
- **CPU time from the kernel.** Per-thread on-CPU time comes from the trace's RUNNING intervals, not from counting
  samples: each test thread's share within 0.004 of its own CPU-time share (band 0.03), 1 and 2 vCPUs.
- **Unwinding without frame pointers.** The [host](host/qperf/) unwinds `.eh_frame` call-frame information of
  `-O2`, stripped binaries, on x86_64 also through signal handlers (the SDP's `_sighandler_info` and `ucontext_t`
  layouts). It reads each object's GNU build-id from target memory and refuses a host file that differs.
- **Report and gate.** Findings as plain sentences computed from trace numbers; receive-to-reply timelines of the
  slowest requests; one flame graph across processes with a box at each message hop; `qperf diff`, `qperf watch`,
  `qperf check` (exit status, JUnit XML) and `qperf mcp` (read-only queries of a saved recording).

## Why you can trust these numbers

- **Ground truth, not self-agreement.** Each demo server logs which of its threads received each message.
  [`check/join_check.py`](check/join_check.py) compares qperf's join with that log: every logged message is in the
  trace on the same thread, and every joined sample is on the right thread. 100.00 % on every hop of every boot;
  none joined to a wrong thread.
- **A control, not one before/after.** Fresh recordings: `qperf check` failed in 5 of 5 with the planted lock and
  passed in 5 of 5 fixed ([evidence](docs/evidence/ab-2026-12-15/README.md)).
- **Bands before results.** [`check/bounds.conf`](check/bounds.conf) starts with "Do not change a band after seeing a
  result". Every band is dated; one was added after a failed run (12 Dec) and two after earlier runs had been seen, and each says so. When a loaded run missed a band, the band was
  kept and the check run again.
- **Checks that cannot pass by accident.** The kill test passes only if a `SIGKILL` really left a thread held and
  `qps --release` freed it. The non-root check passes only if recording a root-owned program is refused. The
  accuracy check passes only if a stale host binary is refused.
- **Every run says why it stopped** (finished, time cap, error, crash), and failures stay in the record. A full disk
  once made `qps` exit 0 with damaged files; it now checks every write, and that check later caught an
  out-of-memory run. A fix that "changed nothing" had never run (an argument-count switch); the switch is now an
  environment variable.
- **Each sample checked.** A second register read; samples whose registers moved are dropped and counted. 10-minute
  stress run: 613,577 samples, 0 errors, 0 unstable, 0 threads left held; on aarch64 572,755 samples, the same zeros (QEMU, indicative).
- **The sampler's own blind spot, measured and avoided.** Running above the sampled threads, `qps`'s own state
  view sees a busy thread as idle (0.000 against a true share of 0.49 on 1 vCPU), so qperf takes CPU time from the
  trace's RUNNING intervals instead: within 0.004.
- **Reading the hosted reports:** their summary line "REPLY-blocked joined: 3833/3835" counts the reply-blocked
  samples of that one recording that were joined; the 100 % is the separate check against the servers' own logs
  (gate ≥ 99 %). The line "server samples shown under their client: 0" is the on-CPU view's counter and stays 0 in
  the wall-time view these pages use.
- **Tests that catch regressions.** 31 host unit tests; they fail when an old rule is put back (mutation check). A
  fresh clone passes `check.sh quick`.
- **The report says what it could not see:** lost trace buffers come first, samples read after the thread blocked
  are labelled, a warning appears when the sampler ran below a sampled thread, and every stack carries its unwind
  stop reason.

## Try it

```bash
git clone https://github.com/py-tr/qperf.git && cd qperf
./qperf diff docs/before.folded docs/after.folded       # no QNX needed: Python 3 + pyelftools, one minute
./check/check.sh quick                                  # with QNX SDP 8.0: builds, boots QNX 8.0 in QEMU, checks (~10 min)
```

---

## The demo in detail

```
reader (prio)   sampling only        the same samples + the kernel event trace (tracelogger)
thread 2 (10)   → qd_sensor   799    → qd_sensor thread 4 · received at 10, reached 30 during the request → waiting for a lock  442
thread 3 (10)   → qd_sensor   798    → qd_sensor thread 2 · received at 10, reached 30 during the request → waiting for a lock  454
thread 4 (30)   → qd_sensor   792    → qd_sensor thread 3 · 30                                            → waiting for a lock  398
                                     → qd_sensor thread 3 → io_read → qd_worker thread 3 · 30 → worker_compute                  203
```

Sample counts; the most frequent stacks of each reader thread. Sampling alone also shows qd_sensor's pool threads
blocked on a mutex, but not which pool thread has which reader's request. With the trace, the urgent reader's
request (priority 30) waits for a lock in the same framework function as the two priority-10 readers' requests.

A second demo, `qd_client → qd_gateway → qd_worker`, does the same with raw `MsgSend`
([picture](docs/img/flamegraph.png)); the `read()` demo's flame graph is [here](docs/img/flamegraph-read.png).

**Three terms:** *reply-blocked*: a client thread waiting for a server's reply to its message · *message hop*: one
client-to-server message, where the stack continues in the server thread · *`[MUTEX]`*: samples of a thread waiting
for a mutex.

**Why QNX:** QNX 8.0's kernel event trace records which thread received and replied
to a synchronous message, which is what makes an exact join possible. **Scope of the join:** synchronous send /
receive / reply. Deferred replies (a server replies after its next receive), pulses and messages already in flight
when the trace starts are not joined ([Limits](LIMITS.md)). **On aarch64** the `read()` join, unwinding accuracy and
one record run were checked on 3 boots; on 15 Dec also an unprivileged record run with its negative control, the
raw-`MsgSend` join (both hops 100.00 %, 0 wrong) and the 600 s sampler stress run (572,755 samples, 0 left held), one
boot each ([evidence](docs/evidence/aarch64-join-stress-2026-12-15/README.md)). The CPU-time check and signal-handler unwinding are x86_64 results.

More: [Codelab (30 min)](docs/walkthrough.md) · [Slides PDF](docs/qperf-slides.pdf) · [Limits](LIMITS.md) ·
[QNX interfaces used](QNX-EVIDENCE.md).

## Design choices, each with its check

Each row: a common failure mode of profilers, the design choice against it, and its check. The 26 checks of
`check.sh all` run on QNX 8.0 in QEMU (x86_64 and aarch64; indicative). The host-only additions after the full run
(the priority finding, `qperf check`) were re-checked with the quick set and the unit tests. Pass bands are dated
in `check/bounds.conf`; the one added after a failed run says so.

| Failure mode | What qperf does | Check |
|---|---|---|
| `/proc` shows which server process a client waits on, not which thread served it | Joins each reply-blocked sample of a synchronous send to the server thread that received the message, from the kernel trace: 100 % (gate ≥ 99 %) on both hops of both demos (raw `MsgSend` and `read()` on a resource manager) and of the `read()` demo on aarch64, 3/3 boots each, about 2,000 to 6,000 samples per hop and boot, against the servers' own logs; no sample joined to a wrong thread | `check.sh join`, `join-rm` |
| Polled snapshots miss short waits and cannot attribute time to requests | Samples at 100 Hz and builds a receive-to-reply timeline per request from the trace | The lock finding is its output; the breakdown logic is covered by the host unit tests |
| A sampler that runs below the threads it samples under-counts busy high-priority threads | `qps` runs SCHED_FIFO one above the sampled threads (capped at 30) and takes CPU time from the kernel trace's RUNNING intervals: each test thread's trace share within 0.004 of its own CPU-time share (band 0.03), 1 and 2 vCPUs, 3/3 boots | `check.sh bias` |
| Stack walking that needs frame pointers fails on optimised or stripped builds | Unwinds `.eh_frame` of `-O2` code from stripped target binaries, and on x86_64 through a signal handler: every sample of the known call chains correct, about 250 per chain and boot, 3/3 boots on x86_64 and on aarch64; on x86_64 also 172 to 186 samples per boot taken inside a signal handler, all correct. Unmodified zstd 1.6.0: every stack unwound to its thread's entry point ([report](docs/zstd-report.html); one process, so it shows unwinding and waiting, not the message join) | `check.sh accuracy` |
| Symbols from a stale host binary give wrong names silently | Reads each object's GNU build-id from target memory; refuses a host file that differs | `check.sh accuracy` (stale arm) |
| A sampler that stops threads can leave them stopped | Holds one thread at a time and checks that it may release before it holds anything. After SIGKILL of the sampler, held threads are freed with `qps --release`; then none is left held | `check.sh q1` |
| Profiling should not need root | `qps` and `tracelogger` run as an unprivileged uid, started by root via `on` with five abilities; the three `xprocess_*` abilities are limited to that uid, `signal` (stop/continue) and `trace` are system-wide (see [Non-root](#non-root); checked on x86_64 and aarch64) | `QPERF_NONROOT=1 check.sh record` |

## Quick start (host: Linux x86_64 with QNX SDP 8.0, QEMU/KVM, Python 3)

```bash
git clone https://github.com/py-tr/qperf.git && cd qperf
source ~/qnx800/qnxsdp-env.sh          # QNX SDP 8.0 environment (qcc, mkqnximage)
python3 -m venv .venv && . .venv/bin/activate && pip install pyelftools   # or: sudo apt install python3-pyelftools
./check/check.sh quick                 # builds everything, boots QNX 8.0 in QEMU, runs the main checks (~10 min)
```

`./check/check.sh all` runs every check on its required number of boots (about 60 minutes; with
`qemu-system-aarch64` installed it also runs the aarch64 checks). Each run prints why it stopped (finished, time
cap, error), and logs go to `$QPERF_WORK` (default `~/qperf-work/out`). Any single check runs on aarch64 with
`QPERF_ARCH=aarch64le`, e.g. `QPERF_ARCH=aarch64le ./check/check.sh join-rm` (QEMU `virt` board, full emulation).
The host's report logic (time breakdown per request, lock finding, diff) also has unit tests that need no target:
`python3 -m unittest discover -s host/tests`.

### Try it without QNX (1 minute)

The two recordings of the lock example are in `docs/` as folded stacks (the plain text format flame-graph tools
read). With Python 3 and pyelftools, compare them:

```bash
./qperf diff docs/before.folded docs/after.folded -o diff.html
```

It prints the largest changes (`[MUTEX]` at the top) and writes the differential flame graph `diff.html`. The same
files open in other flame-graph tools that read folded stacks (e.g. flamegraph.pl, speedscope).

## Using it on your own target

1. `make` (with the SDP environment) builds `qps`, `qjoin` and the demos into `build/x86_64/`; `make ARCH=aarch64le`
   builds them for aarch64 into `build/aarch64le/`.
2. Make ssh to the target work (key-based).
3. Keep host copies of the binaries you deployed (or their `.sym` files) in a directory tree that mirrors the target
   paths (`--sysroot`), and pass `$QNX_TARGET/x86_64` (or `aarch64le`) as a second `--sysroot` for the system
   libraries.
4. `./qperf record --target root@HOST -p NAME[,NAME...] -d 10 --bin build/x86_64/ --sysroot DIR --sysroot $QNX_TARGET/x86_64 --collapse-system -o report.html`
   (add `--cpu N` to pin qps to one CPU, `--prio N` to set its priority).

`qperf record` copies `qps`, `qjoin` and `libtraceparser.so.1` to the target, starts a wide kernel trace
(`tracelogger -w`) and `qps`, runs `qjoin` on the trace, copies the results back and writes one self-contained HTML
page. What the report contains, besides the flame graph (client at the bottom, a blue box at each message hop
naming the server thread and its priority at receive and the highest during the request):

- **Findings**: plain sentences computed from exact trace numbers, e.g. "Requests to qd_sensor spent 65 % of their
  time waiting for a lock", "… waiting for a CPU", "… on the next server", each pointing at where to look. A lock
  finding names the function the waiting threads are in when they wait for the lock (see the example below).
- **How each server spent its requests**: per server process, the share of request time running, waiting for a
  lock, for a CPU, on the next server, or held by qps (from the kernel trace's RUNNING intervals).
- **The slowest requests as timelines**: one row per thread involved (client, resource-manager pool thread,
  worker), when each held the request, when it actually ran, and why it did not (lock, CPU, next server).

  ![timeline of one slow read(): the resource-manager pool thread held the request almost the whole time without running; red is its wait for a lock, lilac its wait for the worker, yellow its wait for a CPU](docs/img/timeline.png)
- **Where the requests were served**: per client thread, the server threads and their priority (at receive, and
  the highest during the request, not the priority at a given moment, such as a lock wait).

### Commands

| Command | What it does |
|---|---|
| `./qperf record ...` | records unmodified processes by name over ssh and writes one HTML report ([open one](https://py-tr.github.io/qperf/sample-report.html)) |
| `./qperf diff before.folded after.folded -o diff.html` | compares two runs (folded stacks from `--folded`) as a differential flame graph: red = larger share after a change, blue = smaller |
| `./qperf watch --threshold-us 5000 ...` | records short windows until one contains a request slower than the threshold, keeps that window and reports it; the others are deleted on the target, so it can run for a long time to catch a rare slow request |
| `./qperf mcp` | a Model Context Protocol server on stdio: a coding agent can ask a saved recording through four read-only tools (`qperf_summary`, `qperf_slowest`, `qperf_top_stacks`, and `qperf_check`, the CI rules with a PASS/FAIL verdict); it touches no target |
| `./qperf check rec/ --max-lock-share 0.2 --junit check.xml` | pass/fail rules over a recording kept with `record --keep rec/`: no priority level waits behind lower-priority requests for more than a set share of its time (`--max-behind-lower`, default 1 %), optional `--max-lock-share`, optional latency budgets per priority (`--max-request-us 30=3000`: the 99th percentile of receive-to-reply time from the kernel trace); prints PASS or FAIL per rule, exit status 1 if any failed, JUnit XML and a Markdown table (in GitHub Actions: the job summary) |
| `uses: py-tr/qperf@main` | the same check as a reusable GitHub Action: `with: recording: rec/` and `args: --max-request-us 30=3000`; results on the job's summary page |

`./qperf report` re-renders saved results (`--view wall`, `--collapse-system`, `--split-threads` for one root per
client thread with its priority, `--folded` for flame-graph tools).

### Example: a lock found and fixed

The first report of the `read()` demo said that requests to qd_sensor spent 65 % of their time waiting for a lock,
and that 1483 of its 1484 samples waiting on a lock were in the framework function `_resmgr_invoke_handler`, just
before the demo's `io_read` handler. That is the attribute lock: per the QNX documentation, the default `lock_ocb`
callout
([`iofunc_lock_ocb_default()`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/iofunc_lock_ocb_default.html))
locks the attribute structure for each I/O message. The demo's `io_read` kept it while it waited for `qd_worker`,
so its three pool threads served one read at a time: a classic resource-manager mistake, reproduced in the demo.
`io_read` now calls `iofunc_attr_unlock()` before the blocking call and `iofunc_attr_lock()` after it
(`demo/qd_sensor.c`; `QD_HOLD_LOCK=1` runs the old version). Recorded again the same way, then compared with
`qperf diff` on the wall-time flame graphs:

| | before | after |
|---|---|---|
| finding for qd_sensor | 65 % of request time waiting for a lock | 74 % waiting on the next server (qd_worker) |
| `[MUTEX]` in the wall-time flame graph | 33.3 % of samples | 0.0 % |
| message hops to qd_sensor `prio 10→30` (pool thread received at 10, reached 30 during the request) | 18.1 % | 0.1 % |
| `qperf check` | FAIL, exit status 1 | PASS, exit status 0 |

![qperf diff of the read() demo before and after releasing the attribute lock: the MUTEX box disappears (blue), io_read and the worker grow (red)](docs/img/diff-lock.png)

Reports: [before](docs/sample-report.html), [after](docs/sample-report-after.html), [diff](docs/diff-lock.html).
To do it yourself, step by step: [the codelab](docs/walkthrough.md). The next finding points at qd_worker, which is
now where the requests wait. (The project's own demo programs, QNX 8.0 on QEMU, indicative.)

### Non-root

`qperf record --as-user UID` runs the sampler and the trace as `UID`. Root starts them with `on` and grants five
abilities; the three `xprocess_*` abilities are limited to that uid; `signal` (stop/continue) and `trace` are system-wide:

```
qps:          on -u UID:UID -A nonroot,allow,inherit,xprocess_query:UID-UID \
                            -A nonroot,allow,inherit,xprocess_mem_read:UID-UID \
                            -A nonroot,allow,inherit,xprocess_debug:UID-UID \
                            -A nonroot,allow,inherit,signal:23-25  qps ...
tracelogger:  on -u UID:UID -A nonroot,allow,inherit,trace  tracelogger ...
qjoin:        no abilities (it only reads the trace file)
```

Checked on x86_64 and on aarch64 ([aarch64 run, 15 Dec](docs/evidence/nonroot-aarch64-2026-12-15/README.md)), each with the negative control: as the unprivileged user, recording a root-owned process is refused.

[LIMITS.md](LIMITS.md) lists what cannot be limited (`signal` is limited by signal number, `trace` is system-wide).

## Repository

| Path | What |
|---|---|
| `target/` | `qps.c` (sampler), `qjoin.c` (trace join) |
| `host/qperf/` | `qperf record` / `report` / `diff` / `watch` / `mcp` / `check` (Python 3, pyelftools) |
| `demo/` | two demo chains, each server logging its own ground truth: `qd_reader → qd_sensor → qd_worker` (plain `read()` on a resource manager with a dispatch thread pool) and `qd_client → qd_gateway → qd_worker` (`MsgSend` to pool servers found by name) |
| `tests/targets/` | test programs with known behaviour (`busy`, `churn`, `duty`, `chains`) |
| `check/` | `check.sh` and the checks; pass bands are written in `check/bounds.conf` before the runs they judge; one was added after a failed run (12 Dec: a 50 ms trace-start window, after an aarch64 failure) and two after earlier runs had been seen; each says so |

[LIMITS.md](LIMITS.md) lists what qperf does not do. [QNX-EVIDENCE.md](QNX-EVIDENCE.md) lists the QNX 8.0 APIs and
where they are used. [THIRD_PARTY.md](THIRD_PARTY.md) lists third-party software. [JUDGES.md](JUDGES.md) is a
five-minute review path.

qperf is one of several separate projects by one entrant; they share no code.

## Licence

Apache License 2.0, see [LICENSE](LICENSE).
