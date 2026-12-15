# qperf file formats (v1)

Both target tools write **JSON Lines**: one JSON object per line, each with `"type"`. Addresses are hex strings
(`"0x7ffd1234"`) because they can exceed 2^53. Times named `cc`, `t`, `t0`, `t1`, `t_rcv`, `t_rep` are
`ClockCycles()` values; the kernel trace uses the same clock, so qps and qjoin times compare directly.

## qps output

### `meta` (first line)
```json
{"type":"meta","version":1,"qps":"1.0","arch":"x86_64","os":"qnx","hz":100,"source":"procfs-hold",
 "start_ns":123,"start_cc":456,"cycles_per_sec":3882897767,"stack_bytes":8192,"trace_event":1031}
```
`trace_event` is the user trace event qps logs at the start of every round (0 if `--no-trace-events`).

### `maps` (one per process, before its samples)
```json
{"type":"maps","pid":282643,"comm":"qd_worker","path":"/data/var/qperf/qd_worker","maps":[
  {"start":"0x4263c70000","end":"0x4263c72000","offset":"0x0","path":"/data/var/qperf/qd_worker","perm":"r-x",
   "debug_vaddr":"0x0","build_id":"4f3a3af5e125441488f8b8cedea877e4"}]}
```
Executable mappings only. `debug_vaddr` is the ELF address of the mapping start (`DCMD_PROC_MAPDEBUG`); the host
uses it for boot-image (`/proc/boot`) files, whose map offset is not an offset in the ELF file. `build_id` is read
from the loaded object's `PT_NOTE` in target memory; the host refuses a host file whose build-id differs.

### `sample` (one per thread per round)
```json
{"type":"sample","round":482,"t_ns":36493714062,"cc":142104851632,"cc_read":142104878760,
 "pid":282644,"tid":4,"comm":"qd_gateway","state":"REPLY","held_state":"REPLY","prio":10,"cpu":1,
 "ipinval":false,"flags":"0x1","win_us":22,
 "regs":{"ip":"0x569d04f960","sp":"0x3db060d7e8","fp":"0x3db060d920","rbx":"0x0","r12":"0x0","r13":"0x0","r14":"0x0","r15":"0x0"},
 "stack":{"addr":"0x3db060d7e8","b64":"..."},
 "blocked":{"nd":0,"pid":282643,"chid":1,"scoid":1073741826,"coid":3,"flags":0}}
```
| Field | Meaning |
|---|---|
| `cc` | ClockCycles when qps started this thread's sample (before the hold) |
| `cc_read` | ClockCycles right after the held thread's state was read; the join uses this time |
| `state` | thread state before the hold |
| `held_state` | thread state while held (`STOPPED` for a thread stopped while executing; blocking states stay as they are) |
| `win_us` | how long the thread was held for this sample |
| `stack` | a copy of the stack from `sp`, at most `stack_bytes` (shorter at the top of the stack) |
| `blocked` | for SEND/REPLY-blocked threads: the server process and connection (`blocked.connect`) |
| `receive_chid` | for RECEIVE-blocked threads: the channel |

At the end qps prints a `QPS-RESULT` line on stderr: rounds, samples, errors by kind, hold-window statistics,
`held_after` (threads stopped at the end), `stopped_before` (threads already stopped by someone else when qps started) and `write_errno`. Exit codes: 0 ok, 1 errors, 2 setup refused/failed, 3 a
thread was left held.

## qjoin output

| Record | Fields |
|---|---|
| `ipc` | `rcvid`, `client_pid`, `client_tid`, `server_pid`, `server_tid` (the thread that received), `msg_prio`, `server_prio_rcv`, `server_prio_min`, `server_prio_max` (during the service), `t_rcv` (MsgReceive exit), `t_rep` (MsgReply/MsgError entry, `null` if still open at the end) |
| `run` | `pid`, `tid`, `cpu`, `t0`, `t1`, `left` (thread state number it left RUNNING for); only for the pids given with `-p` |
| `st` | `pid`, `tid`, `t`, `s` (thread state number entered at `t`, every state except RUNNING); only with `-S`, for the pids given with `-p` |
| `cputime` | `pid`, `tid`, `cycles` on a CPU, `span` of the trace |
| `oncpu` | at each qps round event: `cc`, `cpu` (qps's CPU), `running` (`[pid,tid,prio]` per CPU), `preempted` |
| `reply_without_receive` | a reply whose receive is not in the trace (the message started before the trace) |
| `qjoin_summary` | counters, `dropped_buffers` (must be 0 for a trustworthy join), `thread_table_full` and `open_table_full` (events dropped because a table was full; 0 normally) |
