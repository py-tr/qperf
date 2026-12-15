# The lock you didn't write: trace a slow `read()` into a QNX 8.0 resource manager, fix it, and gate it in CI

**What you'll do:** your client only calls `read()`. The time goes to a lock you never wrote: the
resource-manager framework's default `lock_ocb` holds the device's attribute lock around your `io_read`. A CPU
profile misses it, because nothing is running. You will follow each blocked read across `MsgSend` into the pool
thread that received it, see that lock in a wall-time flame graph, fix it with two documented calls, and end with a
JUnit check that fails before the fix and passes after it.

**What you'll learn:** how a blocked client's stack continues into a server thread through QNX 8.0's kernel event
trace; why a resource manager's pool threads can serve one request at a time; the rule for blocking inside an
`io_*` handler; how to keep a fix from regressing with `qperf check`.

**Time:** about 30 minutes, including two QNX 8.0 boots in QEMU (or 5 minutes on the no-QNX path below).

**You need:** a Linux x86_64 host with KVM (`ls /dev/kvm`), QEMU (`qemu-system-x86_64`), Python 3 with venv (`sudo apt install python3-venv` on Ubuntu), an
OpenSSH client (`ssh`, `scp`), and QNX SDP 8.0 installed (including `mkqnximage`). Set up one terminal and keep it open; every command below assumes it:

```bash
git clone https://github.com/py-tr/qperf.git && cd qperf
export QNX_SDP=~/qnx800 QPERF_WORK=~/qperf-work      # change QNX_SDP if your SDP is elsewhere
source $QNX_SDP/qnxsdp-env.sh
python3 -m venv .venv && . .venv/bin/activate && pip install pyelftools
./qperf diff docs/before.folded docs/after.folded -o /tmp/smoke.html   # smoke check: prints a table, no QNX boot
```

(Optional: `./check/check.sh quick` runs the project's main checks in about 10 minutes.) **No KVM or no SDP?** Take Path B below.

**What you'll end with:** a report that names the pool thread that has each request and why it waits, and a CI
check that fails before the fix and passes after it:

![Same samples. Left: sampling only. Right: with the kernel event trace, each read continued into the pool thread that received it](img/trace-off-on.png)

Everything here runs on the project's own demo programs: `qd_reader` (three threads calling `read()` on
`/dev/qd_sensor`, two at priority 10, one at 30), `qd_sensor` (a resource manager with a pool of three threads) and
`qd_worker` (the process `qd_sensor` hands the heavy part of each read to). Figures are indicative; your counts will
differ a little from run to run.

## No QNX? Path B (5 minutes, any host with Python 3)

Two real recordings of this demo ship with the repository (`docs/evidence/ab-2026-12-15/recordings/`): one with the
lock mistake ("planted"), one fixed. One command unpacks them and runs Steps 2, 6 and 7 for you:

```bash
git clone https://github.com/py-tr/qperf.git && cd qperf && pip install pyelftools
sh check/try-without-qnx.sh
```

**You should see** the findings (`… spent 66 % of their time waiting for a lock …`), the diff (`[MUTEX]` at the top,
down to 0.0 %), `qperf check` failing on the planted recording (exit status 1) and passing on the fixed one (exit
status 0), and a coding agent's view of the slowest request. Then follow the steps below with these files instead of
`$QPERF_WORK/out/record-bootN`: `try-out/planted/` and `try-out/fixed/` hold `samples.jsonl` and `join.jsonl`, and
`try-out/planted.html` / `fixed.html` / `diff.html` are the reports. In Step 4 drop the two `--sysroot` options:
without the target binaries, functions inside the demo show as addresses, while the findings, timelines and checks
(computed from the trace) are complete. Step 5 (reading the fix) needs only the source. Also works in
[GitHub Codespaces](https://codespaces.new/py-tr/qperf).

## How it works, in three lines

1. **Sample:** `qps` holds one thread at a time (`ThreadCtlExt`), copies its registers and the top of its stack
   through `/proc`, and releases it.
2. **Trace:** at the same time `tracelogger -w` records the kernel event trace; `qjoin` (with `libtraceparser`)
   turns each `MsgReceive` and `MsgReply` into one record: which server thread received which client's message, at
   which priority.
3. **Join:** on the host, each sample of a client blocked waiting for a reply continues into the server thread that
   received its message. One HTML report shows the result.

## Step 1. Record the slow version

**Goal:** boot QNX 8.0 with the demo in its original, slow form, and record it for 8 seconds.

```bash
QPERF_DEMO=rm QPERF_DEMO_SLOW=1 ./check/check.sh record 1
```

This builds the demo from source and a QNX image, boots it in QEMU, and runs `qperf record` from the host over
ssh. `QPERF_DEMO_SLOW=1` starts `qd_sensor` with `QD_HOLD_LOCK=1`, the version with the mistake. The first run
builds quietly for a few minutes (log: `$QPERF_WORK/out/build-record.log`), then prints `record boot 1: start …`.
The command it runs is the one you would use on your own target (plus `--key` and `--ssh-option` for your
ssh setup):

```
qperf record --target root@127.0.0.1:22301 -p qd_reader,qd_sensor,qd_worker -d 8 \
    --traceparser $QNX_SDP/target/qnx/x86_64/usr/lib/libtraceparser.so.1 --bin … --sysroot … -o record-boot1.html --keep record-boot1
```

On the target this copies and starts `qps` (the sampler), `tracelogger -w` (the kernel event trace) and `qjoin`,
then copies the results back.

**You should see**, among the last lines, findings like these (a third, about `qd_worker`, sits between them) (your numbers will be close, not equal; process ids
and the tails of long lines are shortened as `(…)`):

```
FINDING: Requests to qd_sensor (…) spent 66 % of their time waiting for a lock (…): its threads take turns on a lock. …
FINDING: Priority-30 requests to qd_sensor (…): 3545 of 3547 waited for a lock while exactly one other qd_sensor thread was serving a lower-priority request (priority 10); that is 50 % of their time. …
record boot 1: STOP REASON: finished (record rc=0); qemu stopped by PID
```

## Step 2. Read the findings

**Goal:** see where the request time went, without reading a single stack yet.

Open `$QPERF_WORK/out/record-boot1.html` in a browser. The page starts with **Findings**:

> Requests to qd_sensor (…) spent 66 % of their time waiting for a lock (…): its threads take turns on a lock. …
> 1521 of its 1521 samples waiting on a lock were taking it in _resmgr_invoke_handler. That is the
> resource-manager framework, before your io_* handler.

![the Findings card: the lock share and where the lock is taken](img/finding-card.png)

Three facts are already on the table: the client only sees `read()`; the time is inside the resource manager's
pool threads; and those threads mostly wait for a lock in the framework, **before** your handler runs. The second
finding adds the real-time part: the priority-30 reader's requests waited behind a priority-10 one. The holder's
priority rose to 30 during its request, and the urgent requests still waited behind it. qperf infers the holder; it names one only when there is exactly one candidate.

## Step 3. Look at one slow request

**Goal:** see one request, thread by thread.

Scroll to **Slowest requests, as timelines**. Each row is a thread that held the request: the client, the pool
thread of `qd_sensor` that received it, and the `qd_worker` thread it called. The blue bar is the time that thread
held the request; the green line inside it is when it actually ran; the coloured gaps say why it did not.

![timeline of one slow read(): the pool thread held the request almost the whole time without running; red is its wait for a lock](img/timeline.png)

**You should see** red (waiting for a lock) filling most of the pool thread's bar, and a short worker bar: the
worker is not the problem yet.

## Step 4. See where the threads wait

**Goal:** a flame graph of waiting time, not only CPU time. Re-render the same recording without recording again:

```bash
D=$QPERF_WORK/out/record-boot1
./qperf report $D/samples.jsonl --trace $D/join.jsonl --sysroot $QPERF_WORK/sysroot --sysroot $QNX_SDP/target/qnx/x86_64 \
        --view wall --collapse-system --split-threads --folded before.folded --html before-wall.html
```

**You should see** in `before-wall.html` the pool threads of `qd_sensor` with wide `[MUTEX]` boxes on the grey
system-code boxes of the framework, beside the `io_read` boxes. That is the attribute lock: the default `lock_ocb`
callout ([`iofunc_lock_ocb_default()`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/iofunc_lock_ocb_default.html))
locks the device's attribute structure for each I/O message.

![wall view: wide [MUTEX] boxes on the framework's system code, next to io_read](img/flamegraph-read.png)

This is waiting time, not CPU time: the `[MUTEX]` boxes are samples of threads that were not running, so an
on-CPU profile of this program looks fine.

**Why the lock is held, and the rule.** The framework calls the `lock_ocb` callout before every I/O handler, and
the default one locks the `iofunc_attr_t`. For your own resource managers: do not block (`MsgSend`, I/O, sleep)
while holding it. Release it with
[`iofunc_attr_unlock()`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/iofunc_attr_unlock.html)
around work that touches neither the attribute nor the OCB, and take it back with
[`iofunc_attr_lock()`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/iofunc_attr_lock.html)
before any `iofunc_*` helper or the reply.

## Step 5. Fix the handler

**Goal:** stop holding the lock across the blocking call.

Open `demo/qd_sensor.c`, function `io_read`. The handler runs a filter and then waits for `qd_worker` with
`MsgSend`; neither touches the attribute structure or the OCB. In the slow version it keeps the attribute lock for
all of that, so the three pool threads serve one read at a time. The fix releases the lock around the wait and
takes it back before the reply is built. These are lines 35 to 40 of `demo/qd_sensor.c`:

```c
if (opt_hold_lock == 0) iofunc_attr_unlock(&attr);
uint32_t v = sensor_filter((uint32_t)ctp->info.tid * 2654435761u);
qd_req_t fw = { QD_MSG_WORK, 0, 40, v, (uint32_t)gettid() };
qd_rep_t r = { 0, 0 };
if (worker_coid != -1) MsgSend(worker_coid, &fw, sizeof fw, &r, sizeof r);
if (opt_hold_lock == 0) iofunc_attr_lock(&attr);
```

The fix is in place; `QD_HOLD_LOCK=1` (set by `QPERF_DEMO_SLOW=1`) skips it, which is how Step 1 recorded the slow
version. **Try it yourself:** comment out the two `iofunc_attr_*` lines and run `QPERF_DEMO=rm ./check/check.sh record 3` (boot 3, so your
Step 1 recording stays as it is; `check.sh` rebuilds the demo from source): the lock finding comes back. Restore the two lines before Step 6.

## Step 6. Record again and compare

**Goal:** prove the fix with numbers from both recordings.

```bash
QPERF_DEMO=rm ./check/check.sh record 2
D=$QPERF_WORK/out/record-boot2
./qperf report $D/samples.jsonl --trace $D/join.jsonl --sysroot $QPERF_WORK/sysroot --sysroot $QNX_SDP/target/qnx/x86_64 \
        --view wall --collapse-system --split-threads --folded after.folded --html after-wall.html
./qperf diff before.folded after.folded -o diff.html
```

**You should see** `[MUTEX]` at the top of the list, from about a third of all samples to none (the published
recordings give these numbers; yours will be close):

```
  before    after   change  frame
   33.3%     0.0%   -33.3   [MUTEX]
   17.8%    45.8%   +28.0   io_read
```

![qperf diff: the MUTEX box is gone (blue), io_read and the worker grew (red)](img/diff-lock.png)

`diff.html` is the differential flame graph (blue: a smaller share than before, red: larger). The new report's
findings no longer mention a lock; they say requests to `qd_sensor` now spend most of their time waiting on the next
server, `qd_worker`: that is where to look next.

## Step 7. Make it a CI check

**Goal:** fail the build if urgent requests wait behind lower-priority ones again.

```bash
./qperf check $QPERF_WORK/out/record-boot1 --max-lock-share 0.2 --junit before.xml; echo "exit $?"
./qperf check $QPERF_WORK/out/record-boot2 --max-lock-share 0.2 --junit after.xml;  echo "exit $?"
```

**You should see** for the slow recording (shortened; the PASS lines for `trace complete` and `qd_worker` are
left out):

```
FAIL  waits behind lower priority: priority-30 requests to qd_sensor (…): 49.8 % of their time …; limit 1.0 %
FAIL  lock share: qd_sensor (…): 65.9 % of request time waiting for a lock; limit 20.0 %
qperf check: 3 passed, 2 failed
exit 1
```

and for the fixed one:

```
PASS  waits behind lower priority: priority-30 requests to qd_sensor (…): 0.0 % of their time …; limit 1.0 %
PASS  lock share: qd_sensor (…): 0.0 % of request time waiting for a lock; limit 20.0 %
qperf check: 5 passed, 0 failed
exit 0
```

![qperf check: FAIL before the fix, PASS after](img/fix-ci.png)

The JUnit files go straight into a CI job's test report. On five fresh recordings of each build, the slow one failed
5 of 5 times and the fixed one passed 5 of 5 ([evidence](evidence/ab-2026-12-15/README.md)).

## Check yourself

1. Why does an on-CPU profile of this program look fine, although reads are slow? *(The pool threads were waiting
   for a lock, not running; only a wall-time view or the trace shows them.)*
2. Which callout takes the lock before `io_read` runs, and what does it lock? *(`lock_ocb`; by default
   `iofunc_lock_ocb_default()` locks the device's attribute structure.)*
3. What must your handler do before it calls an `iofunc_*` helper or builds the reply, if it released the lock?
   *(Take it back with `iofunc_attr_lock()`.)*

## Troubleshooting

- **`No module named elftools`:** the venv is not active in this terminal; run `. .venv/bin/activate`.
- **The demo never becomes ready:** KVM is missing (`ls /dev/kvm`) or the ssh port is in use; set another port with
  `QPERF_SSH_PORT=22311` and run the step again.
- **`check.sh` stops with a reason other than "finished"** (for example "cap"): the host was busy; run the step
  again. Every run prints why it stopped, and its log is in `$QPERF_WORK/out`.
- **A warning "… is not the binary that ran as … (build-id …); its frames are unnamed":** the host copy is not
  the one that ran on the target. Run the `check.sh` step again: it rebuilds the target binaries into
  `$QPERF_WORK/bin`, which the report reads through `$QPERF_WORK/sysroot`. qperf never names functions from a
  different build.
- **`qperf check` says the directory needs `samples.jsonl` and `join.jsonl`:** point it at the raw-files directory
  of a recording (`$QPERF_WORK/out/record-bootN`), or record your own with `qperf record --keep DIR`.

## What you used

- QNX 8.0's kernel event trace (`tracelogger -w`, `libtraceparser`), synchronous message passing
  (`MsgSend` / `MsgReceive` / `MsgReply`), the resource-manager framework (`lock_ocb`, `iofunc_attr_unlock` /
  `iofunc_attr_lock`), thread priorities, and `ThreadCtlExt` with procfs.
- `qperf record`, `qperf report --view wall`, `qperf diff` and `qperf check`.

## Next steps

- Profile your own processes: "Using it on your own target" in the [README](../README.md) (by process name over ssh,
  unmodified and stripped binaries, as an unprivileged user with `--as-user`).
- What qperf does not do yet: [LIMITS.md](../LIMITS.md).
- Source, issues and the other demo (raw `MsgSend` through a gateway): [github.com/py-tr/qperf](https://github.com/py-tr/qperf).
