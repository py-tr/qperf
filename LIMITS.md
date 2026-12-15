# Limits

What qperf does not do, or does only under conditions. Every number in this repository comes from the project's own test
programs (and one recording of unmodified zstd 1.6.0) on QNX 8.0 in QEMU (x86_64 with KVM; aarch64 with full emulation where stated) and is indicative only.

## Platform
- **x86_64 and aarch64.** All checks run on x86_64 (QEMU with KVM, 1 and 2 vCPUs). On aarch64 (QEMU `virt`,
  Cortex-A57, full emulation) the `read()` join (`join-rm`), the unwinding of known call chains and one record run
  were checked (`check.sh` with `QPERF_ARCH=aarch64le`), and on 15 Dec, one boot each: an unprivileged record run with its negative control
  ([evidence](docs/evidence/nonroot-aarch64-2026-12-15/README.md)), the raw-`MsgSend` join and the 600 s sampler
  stress run ([evidence](docs/evidence/aarch64-join-stress-2026-12-15/README.md)). **The CPU-time check and unwinding through a signal handler are x86_64 only**: on aarch64 a stack sampled inside
  a signal handler ends at libc's signal trampoline (`__signalstub`).
- **Tested on QEMU only.** Real hardware and larger CPU counts are untested.

## Sampling
- **A held thread is held.** In the default mode qps holds one thread at a time, waits until it is off its CPU,
  copies its registers and the top of its stack, and releases it. The window is short (qps prints its own
  window statistics at the end of every run) but not zero.
- **qps's priority.** By default qps runs SCHED_FIFO one priority above the highest sampled thread, at most 30
  (`--prio` sets it). So it pre-empts the sampled threads at or below 30 for the length of each sampling round.
  On a system with real-time threads, pin qps to a CPU they do not use (`--cpu`) and set `--prio` below them.
- **The effect of sampling on the timing of the sampled threads is not checked in this repository.**
- **Threads above qps's priority are under-counted in the flame graph.** While such a thread runs on qps's CPU,
  qps cannot run, so it never sees that thread running there; the report prints a warning naming these threads.
  Their CPU time in the per-thread table (from the kernel trace) is still exact.
- **The flame graph's sample shares are approximate.** With qps above its targets, the share of samples counted
  on a CPU per test thread was within 0.1 of the thread's own CPU-time share (largest seen 0.09; `check.sh bias`,
  reported, not gated; own test programs, QEMU). Per-thread CPU time comes from the trace and is within the band in `check/bounds.conf`.
- **One recording per target at a time.** `qperf record` uses fixed file names in `/tmp/qperf` and `/dev/shmem`; if
  the host is interrupted, the trace and sample files stay in `/dev/shmem` until the next run removes them. In root
  mode tracelogger runs at priority 60; as a non-root user it runs at the priority it was started with.
- **Samples the writer could not keep up with** are dropped and counted; `qperf record` warns about them, but the
  report itself does not show the count. Lost kernel-trace buffers are shown in the report.
- **Remote recording needs ssh to get CPU time.** On a target whose only CPU is saturated by threads above the
  ssh server's priority, `qperf record` cannot connect; run `qps` and `qjoin` on the target directly instead.
- **If qps is killed with SIGKILL while it holds a thread, that thread stays held.** `qps --release <pid>` frees
  it; the robustness check does this after SIGKILL and then finds no thread held. On SIGINT, SIGTERM and SIGHUP qps
  releases the thread itself; a handler for fatal signals inside qps also tries to (not covered by a check).
- **`--mode stop`** stops the whole process each round. Do not use it on a process that may exit or be killed
  while it is sampled; the default hold mode is safe for that.
- **A running thread is read when it next leaves its CPU.** If it leaves by blocking, the stack shows the
  blocking call. The report labels such samples ("read after it blocked") instead of counting them as the code
  that was running.
- **Other tools that stop threads.** qps reads a thread that is already stopped (by a debugger, SIGSTOP or the
  program itself) without holding or releasing it. Do not sample a process while another tool holds or releases its
  threads: if that tool stops a thread just as qps holds it, qps's release also ends that tool's stop.
- **When a sampling round does not fit its period** (many threads, a slow target), qps rests as long as the round
  took before the next one, so it never keeps a CPU busy above lower-priority threads; the achieved rate
  (`achieved_hz` in qps's result line) is then lower than `-r`.
- **The work directory on the target** (`--workdir`, default `/tmp/qperf`) is deleted and created again on every
  run and must allow running programs.
- **Binaries are looked up only under `--sysroot`** (and `--symdir`); paths in a recording cannot leave those
  directories. `--host-paths` also tries the recorded path itself on the host, for recordings made on that host.
- **qps refuses** pid 0/1, itself, `procnto*` and `devc-*` drivers. Do not sample the server that stores qps's own
  output file (for example the file system holding `-o`): writing would wait for a thread qps holds.
- **Caps:** at most 16 processes, 512 threads per process and 1024 mappings per process; qps warns when it reaches
  one.
- **`--cpu`** pins the sampling thread only; qps's writer thread (lower priority, writes the output file) is not
  pinned.
- **Lock findings** name the function the waiting threads are in when they wait for a lock, not the thread that
  holds it. qperf records no mutex address, so two threads waiting in the same function are not shown to wait for
  the same mutex.
- **"Waited behind a lower-priority request"** (the finding and the `qperf check` rule) infers the lock holder: while
  a request's server thread waits for a lock, the server's other threads that hold an open request and are not
  waiting for a lock themselves are the candidates. Only waits with exactly one candidate are counted; the others are
  reported as "not counted". The holder may be wrong when a lock is held outside a request, or by a thread of another
  process. The check's default limit (1 % of a priority level's request time) is a starting point, not a rule of QNX.
- **Names:** threads are shown by number (tid), not by thread name; inlined functions appear under the function they
  were inlined into, and there are no source file and line numbers.
- **Stack copy:** at most `--stack` bytes (default 8192) from the stack pointer. Deeper stacks are cut, and the
  report marks them `[stack cut: ...]`.
- **Shared libraries loaded after qps starts** (dlopen) are not in the map list, and their frames are unnamed.
- **Non-root use** needs the procmgr abilities `xprocess_query`, `xprocess_mem_read` and `xprocess_debug`
  limited to the target's uid, and for hold mode `signal:23-25` (SIGSTOP to SIGCONT). The signal ability is
  limited by signal number, not by uid: it lets qps stop and continue any process. The `trace` ability that
  tracelogger needs is system-wide: the trace records every process. qps checks at start that it
  may release threads, and refuses to sample if not, so it never holds a thread it cannot release. qps names
  the missing ability when access is refused.

## Join and on-CPU time (need a kernel trace)
- **Request time is receive to reply.** A request's time starts when the server thread's MsgReceive returns. Time the
  message spent queued, or the server thread spent waking up before it received, is in no number; samples of the
  client in that window are shown as waiting, not joined.
- **Without a trace** (`--no-trace`), a reply-blocked client is shown with the server process and channel it waits
  on (from `/proc`), not the server thread; the server's own threads are sampled as usual, but nothing links them
  to a client's request. On-CPU time is what qps itself saw, which is biased by the sampler's own priority (see the bias check).
- The join covers synchronous `MsgSend`/`MsgReceive`/`MsgReply`/`MsgError` on channels, where the server replies
  before its next receive. Pulses have no waiting client and are
  not joined. A thread that is SEND-blocked (queued, not yet received) is shown as queued, not as served.
- A message that was already being served when the trace started has no receive event. It is counted and
  reported, not joined. In the first milliseconds of a recording on more than one CPU, a message can also lose its
  receive event, and it is handled the same way.
- On-CPU time is taken from the trace's RUNNING intervals as they are; qperf does not separate interrupt handling
  from the thread that was running.
- **Deferred replies are not joined correctly.** If a server thread receives a second message before it replies to
  the first (a reply sent later, possibly by another thread), the first message is closed early and its reply is
  not matched. The demos reply before the next receive.
- **Pulses** have no waiting client, so work started by a pulse is not linked to anyone.
- **The join is shown on the project's own demos.** The third-party recording in `docs/` (zstd) is one process: it
  shows unwinding and waiting, not the message join.
- **The priority on a message hop** is the server thread's priority when it received the message and the highest it
  had during the request. qperf does not know the priority at a given moment, such as while the thread waited for a
  lock, and does not record why it changed.
- The join tolerance between a sample's time and the trace's kernel-call times is 10 µs.
- **"Displaced by the sampler" is a rule, not a measurement.** A thread counts as on its CPU at a sample if the
  trace shows it running then, or if it was pre-empted on qps's CPU (left it READY) at most 500 µs before qps's
  round began. Another thread pre-empting it first, or a migration in that window, can make the rule wrong for
  that sample. The report shows how many samples the rule added.
- **Time breakdown per request** (lock, CPU wait, next server, held by qps) splits each gap between two RUNNING
  intervals at every state change in the trace (for example MUTEX, then READY when the mutex is handed over).
  Traces from an older qjoin, without these events, label the whole gap with the state the thread left its CPU in.
- **`qperf watch` keeps whole windows.** It records back-to-back trace windows and keeps the first whose slowest
  request is over the threshold; a request that spans two windows is in neither.

## Symbols
- The host needs the exact binaries that ran (or their `.sym` files). A host file whose GNU build-id differs from
  the one read from target memory is refused, and its frames are shown as `[name: build-id mismatch]`. Build
  reproducibly (same directory, `-fdebug-prefix-map`) or keep the binaries that you deployed.
