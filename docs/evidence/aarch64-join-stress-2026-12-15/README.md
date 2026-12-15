# aarch64: raw-MsgSend join and sampler stress, 15 Dec 2026

One boot each of QNX OS 8.0 on the QEMU `virt` board (aarch64, full emulation, 2 vCPUs), with the same pass bands as
on x86_64 (`check/bounds.conf`). Full output: [run.txt](run.txt).

- `QPERF_ARCH=aarch64le ./check/check.sh join 1 16` (`qd_client → qd_gateway → qd_worker`, raw `MsgSend`):
  **JOIN GATE: PASS.** All 14,712 logged messages found in the trace on the same server thread; reply-blocked samples
  joined to the right server thread: hop 1 3,825 of 3,825, hop 2 2,332 of 2,332 (100.00 %), 0 wrong.
- `QPERF_ARCH=aarch64le ./check/check.sh q1 1 600`: **Q1 GATE: PASS**, all cases. 600 s at the 100 Hz setting:
  572,755 samples, 0 errors, 0 unstable, 0 threads left held; target exit and kill, sampler SIGTERM and SIGKILL with
  `qps --release`, refusals, output file.

Both runs stopped with "finished". On x86_64 these checks ran on 3 boots each; on aarch64 one boot each.
The project's own test programs, QNX OS 8.0 in QEMU; indicative.
