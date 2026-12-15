# Third-party software

qperf contains no third-party source code. It uses the following at build or run time:

| Software | Used by | How | Licence |
|---|---|---|---|
| QNX Software Development Platform 8.0 (qcc, headers, libc, `libtraceparser`, `tracelogger`, `mkqnximage`) | target tools, checks | installed by the user; not included in this repository. `qperf record` copies the user's own `libtraceparser.so.1` to the user's target | QNX licence agreement of the user's SDP |
| pyelftools | host (`host/qperf/elfinfo.py`) | `pip install pyelftools` | Unlicense (public domain) |
| Python 3 standard library | host | | PSF licence |
| QEMU | checks | installed by the user | GPL-2.0 |
| OpenSSH client (`ssh`, `scp`) | `qperf record` | installed by the user | BSD-style |

The demo programs (`demo/`) and test programs (`tests/targets/`) are part of qperf.
