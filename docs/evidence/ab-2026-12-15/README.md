# A/B: the planted lock mistake, 5 + 5 fresh recordings (15 Dec 2026)

Ten boots of the QNX 8.0 QEMU image, one after another (`check/check.sh record`, the `read()` demo). In five, the
demo's resource manager `qd_sensor` was started with `QD_HOLD_LOCK=1`: its `io_read()` keeps the attribute lock
across the blocking `MsgSend` to the worker (the planted mistake, `demo/qd_sensor.c`). In the other five it releases
the lock around that call (the fix). Each recording was then checked with
`./qperf check <recording> --max-lock-share 0.2 --junit <file>.check.xml`.

| build | qperf check | "waits behind lower priority" (priority-30 requests to qd_sensor) |
|---|---|---|
| planted lock | FAIL, exit status 1, in 5 of 5 | 49.8-49.9 % of their time |
| fixed | PASS, exit status 0, in 5 of 5 | 0.0 % |

Files: `summary.txt` (one line per run, with why each run stopped), `<build>-<n>.check.txt` (the check's output),
`<build>-<n>.check.xml` (JUnit). The project's own demo programs, QNX OS 8.0 in QEMU; indicative. Pass/fail of
qperf's own check only.

## Re-run it yourself, without QNX

`recordings/planted/` and `recordings/fixed/` hold the raw samples and kernel-trace join (gzipped JSON Lines) of
`slow-1` and `fixed-1`. `sh check/replay-ab.sh` unpacks them and runs `qperf check --max-lock-share 0.2` on both:
the planted build must exit 1 and the fixed build 0. It needs only Python 3 with pyelftools, and it runs in the
repository's GitHub Actions job on every push. (The project's own demo programs, QNX OS 8.0 in QEMU; indicative.)
