# How qperf uses QNX 8.0

qperf is built with the QNX SDP 8.0 toolchain (`qcc -Vgcc_ntox86_64`, `-Vgcc_ntoaarch64le`) and runs its target
parts on QNX 8.0 (tested on QNX 8.0 QEMU target images built with `mkqnximage`: x86_64 with KVM for all checks;
aarch64 for the `read()` join, unwinding accuracy and one record run on 3 boots, and on 15 Dec the raw-`MsgSend`
join, the sampler stress run and unprivileged recording, one boot each). The host part analyses data that
only a QNX 8.0 target produces.

## QNX-specific APIs, by file

| API / facility | Where | What for |
|---|---|---|
| procfs: `/proc/<pid>/ctl` + `devctl()` with `DCMD_PROC_TIDSTATUS`, `DCMD_PROC_CURTHREAD`, `DCMD_PROC_GETGREG`, `DCMD_PROC_INFO`, `DCMD_PROC_MAPINFO`, `DCMD_PROC_MAPDEBUG`, `DCMD_PROC_MAPDEBUG_BASE`, `DCMD_PROC_STOP`, `DCMD_PROC_RUN` | `target/qps.c`: `get_status`, `get_regs`, `proc_state`, `emit_maps`, `exe_path`, `sample_stop` | thread list and state, registers, maps, process state |
| `/proc/<pid>/as` + `pread()` | `target/qps.c`: `read_into`, `build_id` | copy of the stack; the build-id note in target memory |
| `ThreadCtlExt_r()` with `_NTO_TCTL_ONE_THREAD_HOLD` / `_NTO_TCTL_ONE_THREAD_CONT` | `target/qps.c`: `t_hold`, `t_cont`, `release_or_query` | hold one thread at a time; `qps --release` |
| `ThreadCtl(_NTO_TCTL_RUNMASK)`, `SCHED_FIFO`, `mlockall()` | `target/qps.c`: `main` | sampler on its own CPU at a chosen priority, memory locked |
| `ClockCycles()`, `SYSPAGE_ENTRY(qtime)->cycles_per_sec` | `target/qps.c`, `target/qjoin.c`, `demo/*` | one clock shared with the kernel trace |
| `trace_logi()` user events | `target/qps.c`: sampling loop | marks each sampling round in the kernel trace |
| `tracelogger -w` (wide mode) and `libtraceparser` (`traceparser_cs`, `traceparser_cs_range`, `traceparser_get_info`) | `target/qjoin.c` | kernel-call events `__KER_MSG_RECEIVEV` exit, `__KER_MSG_REPLYV` / `__KER_MSG_ERROR` entry, thread-state events (`THRUNNING` ...) with pid, tid and priority; from these, the server thread's priority at receive and its highest during the request |
| Message passing: `name_attach()`, `name_open()`, `MsgReceive()`, `MsgSend()`, `MsgReply()`, `MsgError()`, `struct _msg_info`, `_IO_CONNECT`, `_PULSE_CODE_DISCONNECT` | `demo/qd_common.h`, `demo/qd_*.c` | the demo chain that qperf profiles; each server logs ground truth |
| Resource-manager framework: `dispatch_create()`, `resmgr_attach()` (`/dev/qd_sensor`), `iofunc_func_init()`, `iofunc_attr_init()`, `iofunc_read_verify()`, `iofunc_attr_unlock()`/`iofunc_attr_lock()` around the wait on the worker (the default `lock_ocb` callout locks the attribute structure for each I/O message), `_IO_SET_READ_NBYTES`, `_RESMGR_NPARTS`, thread pool (`thread_pool_create()`, `dispatch_block`/`dispatch_handler`) | `demo/qd_sensor.c` (`io_read`, `main`) | the resource-manager demo: a plain POSIX `read()` in `demo/qd_reader.c` is followed into the pool thread that served it; the lock wait the report found, and its fix (README, "a lock found and fixed") |
| Signal context structures from the SDP headers: `struct _sighandler_info` (`<sys/neutrino.h>`), `ucontext_t` (`<ucontext.h>`), `X86_64_CPU_REGISTERS` (`<x86_64/context.h>`) | `host/qperf/unwind.py` (constants at the top, the `__signalstub` block) | the unwinder continues from a signal handler into the interrupted code |
| procmgr abilities via `on -u ... -A nonroot,allow,inherit,...` (`xprocess_query`, `xprocess_mem_read`, `xprocess_debug`, `signal`, `trace`) | `host/qperf/record.py` (`--as-user`), `target/qps.c` (`explain_open_fail`, release probe) | non-root sampling: `qps` and `tracelogger` started by root via `on` with five abilities; the three `xprocess_*` abilities limited to one uid, `signal` and `trace` system-wide |
| `mkqnximage`, `qemu-system-x86_64`, `pidin`, `slay`/`on` | `check/check.sh`, `check/guest-*.sh` | builds and boots the QNX 8.0 target for every check |
| QNX boot-image libraries (`/proc/boot/libc.so.6` ...) | `host/qperf/unwind.py`, `host/qperf/elfinfo.py` | address mapping via `DCMD_PROC_MAPDEBUG`; symbols from `$QNX_TARGET/x86_64` |

## How to see it work

`./check/check.sh quick` builds the target programs with `qcc`, builds a QNX 8.0 QEMU image with `mkqnximage`,
boots it, and runs the checks inside it. Every check prints PASS/FAIL and why the run stopped. The serial logs
of every boot are kept in `$QPERF_WORK/out/`.
