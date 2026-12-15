# Unprivileged recording on aarch64, 15 Dec 2026

`QPERF_ARCH=aarch64le QPERF_NONROOT=1 ./check/check.sh record 1`: one boot of QNX OS 8.0 on the QEMU `virt` board
(aarch64, full emulation). The demo (`qd_client → qd_gateway → qd_worker`) runs as uid 1000; `qps` and `tracelogger`
run as uid 1000, started by root via `on` with the five abilities in the README (the three `xprocess_*` limited to
that uid).

Result: **PASS**. The recording finished (`STOP REASON: finished (record rc=0)`), and the negative control passed:
as uid 1000, recording a root-owned process was refused. Full output: [run.txt](run.txt).
The project's own demo programs, QNX OS 8.0 in QEMU; indicative.
