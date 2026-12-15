# Review qperf in five minutes

qperf is a sampling profiler I built for QNX OS 8.0. It follows a blocked client's stack into the server thread
that received its message, using the kernel event trace (tracelogger). All figures below come from my own demo
programs on QNX 8.0 in QEMU and are indicative; nothing was tested on real hardware.

## The path

1. **Watch** the film (2:55): [Film (YouTube)](https://py-tr.github.io/qperf/#video).
2. **Open the live report** of the `read()` demo: [sample-report.html](https://py-tr.github.io/qperf/sample-report.html).
   Read the findings at the top, then one timeline, then the flame graph.
3. **Re-run the before/after comparison** (no QNX needed; Python 3 and pyelftools):

   ```bash
   git clone https://github.com/py-tr/qperf.git && cd qperf
   ./qperf diff docs/before.folded docs/after.folded
   ```

   The printed table has `[MUTEX]` at the top: 33.3 % → 0.0 % of all samples.
4. **Pick a criterion below** and follow its links. Film times are approximate.

## The numbers (the same in the film, README, site and Devpost text)

| What | Number | Proof |
|---|---|---|
| Priority-30 requests to qd_sensor that waited for a lock while exactly one other qd_sensor thread served a priority-10 request | 3291 of 3294; 50 % of their time | [docs/sample-report.html](docs/sample-report.html) |
| `qperf check` on fresh recordings: build with the planted lock mistake vs the fixed build | FAIL in 5 of 5 vs PASS in 5 of 5 | [docs/evidence/ab-2026-12-15/](docs/evidence/ab-2026-12-15/README.md) |
| Reply-blocked samples joined to the server thread named by the servers' own logs | 100 % (gate ≥ 99 %), both hops of both demos, 3 of 3 boots | [check/join_check.py](check/join_check.py), [docs/img/checks.png](docs/img/checks.png) |
| Opening finding: requests to qd_sensor waiting for a lock | 65 % of their request time | [docs/img/finding.png](docs/img/finding.png) |
| `[MUTEX]` before → after the two-call fix | 33.3 % → 0.0 % of all samples | [docs/diff-lock.html](docs/diff-lock.html) |
| Next finding after the fix: waiting on the next server | 74 % of request time | [docs/sample-report-after.html](docs/sample-report-after.html) |
| Checks that boot QNX 8.0 in QEMU | 26: 25 passed in the full run on 12 Dec, the 26th on a re-run after a fix to its test script; the quick set passed on the final code | [check/check.sh](check/check.sh), [check/bounds.conf](check/bounds.conf) |
| Host unit tests | 31 | [host/tests/test_report.py](host/tests/test_report.py) |
| Unmodified zstd 1.6.0, `-O2`, stripped, no frame pointers | every stack unwound to its thread's entry point | [docs/zstd-report.html](docs/zstd-report.html) |

The priority-10 thread is the inferred lock holder (qperf records no lock owner). Its priority reached 30 during the
request; QNX mutexes use priority inheritance, the likely reason. 65 % is a share of qd_sensor's request time
(receive to reply); 33.3 % is a share of all samples of all three processes, waiting included.

## Technological Implementation

| Look at | Code | Proof | Film (approx.) |
|---|---|---|---|
| Hold one thread, copy registers and stack, release; no output or allocation while holding | [target/qps.c `sample_hold`](target/qps.c#L329), [`read_into`](target/qps.c#L261) | `check.sh q1` (after SIGKILL of the sampler, `qps --release` leaves none held) | 1:57 |
| Join each message to the thread that received it, from the kernel event trace (tracelogger) | [target/qjoin.c `cb_rx`](target/qjoin.c#L142), [`cb_rp`](target/qjoin.c#L162) | `check.sh join`, `join-rm`: 100 %, gate ≥ 99 % ([check/join_check.py](check/join_check.py)) | 0:26, 2:15 |
| Join samples to messages on the host | [host/qperf/join.py `join_sample`](host/qperf/join.py#L80) | same checks | 1:16 |
| `.eh_frame` unwinding, through a signal handler on x86_64 | [host/qperf/unwind.py](host/qperf/unwind.py#L134) | `check.sh accuracy`, 3 of 3 boots, x86_64 and aarch64; zstd report | 2:15 |
| Build-id read from target memory; stale host files refused | [target/qps.c `build_id`](target/qps.c#L414), [host/qperf/elfinfo.py `read_build_id`](host/qperf/elfinfo.py#L39) | `check.sh accuracy` (stale arm) | — |
| CPU time from the trace's RUNNING intervals | [target/qjoin.c `cb_th`](target/qjoin.c#L91) | `check.sh bias`: band 0.03, 1 and 2 vCPUs, 3 of 3 boots | — |

## Design

| Look at | Code | Proof | Film (approx.) |
|---|---|---|---|
| One command records; one HTML page: findings in plain sentences, slowest requests as timelines, flame graph | [host/qperf/record.py `cmd_record`](host/qperf/record.py#L202), [host/qperf/profile.py `findings`](host/qperf/profile.py#L533), [`request_timelines`](host/qperf/profile.py#L403) | [docs/sample-report.html](docs/sample-report.html), [docs/img/timeline.png](docs/img/timeline.png) | 0:39, 0:47, 1:08 |
| Cross-process flame graph: `read()` → pool thread → `io_read` → worker thread | [host/qperf/profile.py](host/qperf/profile.py) | [docs/img/flamegraph-read.png](docs/img/flamegraph-read.png) | 1:16 |
| Before/after comparison | [host/qperf/diff.py `cmd_diff`](host/qperf/diff.py#L144) | [docs/img/diff-lock.png](docs/img/diff-lock.png) | 1:37 |
| CI rule: exit status and JUnit XML | [host/qperf/check.py `rules`](host/qperf/check.py#L33) | before the fix FAIL (exit 1), after PASS (exit 0) | 1:46 |
| Try it without QNX; walkthrough; limits stated | [docs/before.folded](docs/before.folded), [docs/walkthrough.md](docs/walkthrough.md), [LIMITS.md](LIMITS.md) | `./qperf diff docs/before.folded docs/after.folded` | 2:43 |

## Potential Impact

| Look at | Where | Proof | Film (approx.) |
|---|---|---|---|
| The question: on a microkernel a request's time is in other processes' threads; `/proc` names the process, not the thread. In 2009 a forum answer said a two-thread resource manager executed "serially through io_devctl" | [README, Why](README.md#why-it-matters), [forum thread](https://forums.openqnx.com/t/topic/6052) | — | 0:13 |
| Real-time point: whether an urgent request waited behind lower-priority work, per request | [docs/sample-report.html](docs/sample-report.html) | 3291 of 3294; 50 % | 0:00, 0:55 |
| The shape: client → resource manager → worker pool | [demo/](demo/) | run on my own demo, on QEMU, not on products | 0:13 |
| Non-root recording | [host/qperf/record.py](host/qperf/record.py#L126) | `QPERF_NONROOT=1 check.sh record` (x86_64 and aarch64) | 2:08 |

## Innovation & AI Creativity

| Look at | Code | Proof | Film (approx.) |
|---|---|---|---|
| The kernel event trace used as the key that joins stack samples across processes, per request, with the server thread's priority at each message hop | [target/qjoin.c](target/qjoin.c#L142), [host/qperf/join.py](host/qperf/join.py#L80) | [docs/img/trace-off-on.png](docs/img/trace-off-on.png) | 0:26 |
| A finding about urgent requests waiting behind lower-priority ones, turned into a CI rule | [host/qperf/check.py](host/qperf/check.py#L33) | [docs/sample-report.html](docs/sample-report.html) | 0:55, 1:46 |
| `qperf mcp`: a coding agent queries a saved recording through four read-only tools on the host, including `qperf_check` (the CI rules, PASS/FAIL); nothing runs on the target | [host/qperf/mcp.py `cmd_mcp`](host/qperf/mcp.py#L219) | [docs/img/mcp.png](docs/img/mcp.png) | not in the film |

## Bonus: Best Use of QNX-specific Technologies

| QNX feature | What qperf does with it | Code | Evidence | Film (approx.) |
|---|---|---|---|---|
| Native message passing (`MsgSend` / `MsgReceive` / `MsgReply`) | what is profiled and joined: each blocked sample continues in the receiving thread | [demo/qd_sensor.c `io_read`](demo/qd_sensor.c#L39), [target/qjoin.c `cb_rx`](target/qjoin.c#L142) | `check.sh join`, `join-rm`: 100 % | 0:26, 1:16 |
| Resource managers (thread pool, `lock_ocb`, `iofunc_attr_unlock` / `iofunc_attr_lock`) | `read()` followed into the pool thread; the lock finding and the two-call fix | [demo/qd_sensor.c `io_read`](demo/qd_sensor.c#L26) | 65 % → next finding 74 %; `[MUTEX]` 33.3 % → 0.0 % | 0:47, 1:24 |
| Thread priorities | per message hop: the server thread's priority at receive and the highest during the request; the sampler runs SCHED_FIFO one above its targets, capped at 30 | [target/qjoin.c](target/qjoin.c#L91), [target/qps.c `main`](target/qps.c#L588) | 3291 of 3294; `check.sh bias` | 0:55, 1:57 |
| Kernel event trace (tracelogger) and libtraceparser; `trace_logi` user events | which thread received and replied; when each thread ran; sampling rounds marked in the trace | [target/qjoin.c `cb_rx`, `cb_rp`, `cb_th`](target/qjoin.c#L142), [target/qps.c](target/qps.c#L672) | `check.sh join`, `bias` | 0:26, 1:08, 2:15 |
| procfs devctls and `ThreadCtlExt` one-thread hold | hold one thread, read state, registers and stack, release; `qps --release` | [target/qps.c `sample_hold`](target/qps.c#L329), [`t_hold`](target/qps.c#L142), [`release_or_query`](target/qps.c#L498) | `check.sh accuracy`, `q1` | 1:57 |
| procmgr abilities (`on -A nonroot,...`) | non-root recording: three `xprocess_*` abilities limited to one uid; `signal` and `trace` system-wide | [host/qperf/record.py](host/qperf/record.py#L126), [target/qps.c `explain_open_fail`](target/qps.c#L180) | `QPERF_NONROOT=1 check.sh record` (x86_64 and aarch64) | 2:08 |
| aarch64 (QNX 8.0 `virt`) | `read()` join, unwinding accuracy, one record run (3 boots); on 15 Dec also the raw-`MsgSend` join, the 600 s sampler stress run and unprivileged recording (one boot each) | [check/check.sh](check/check.sh) (`QPERF_ARCH=aarch64le`) | [docs/img/checks.png](docs/img/checks.png), [15 Dec aarch64 runs](docs/evidence/aarch64-join-stress-2026-12-15/README.md), [unprivileged](docs/evidence/nonroot-aarch64-2026-12-15/README.md) | 2:30 |

Every QNX interface with its file and function: [QNX-EVIDENCE.md](QNX-EVIDENCE.md),
[docs/img/qnx-features.png](docs/img/qnx-features.png). What qperf does not do: [LIMITS.md](LIMITS.md).

qperf is one of several separate projects by one entrant; they share no code. Licence: Apache-2.0.
