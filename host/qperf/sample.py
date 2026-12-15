"""Read the JSON Lines sample format described in docs/sample-format.md."""

from __future__ import annotations

import base64
import json
import sys
from dataclasses import dataclass, field
from typing import Iterable, Iterator


def _addr(v) -> int:
    if isinstance(v, int):
        return v
    return int(v, 16) if isinstance(v, str) and v.startswith("0x") else int(v)


@dataclass
class Mapping:
    start: int
    end: int
    offset: int
    path: str
    perm: str = "r-x"
    debug_vaddr: int | None = None   # ELF vaddr of the mapping start (DCMD_PROC_MAPDEBUG)
    build_id: str = ""               # GNU build-id read from target memory by qps

    def contains(self, addr: int) -> bool:
        return self.start <= addr < self.end


@dataclass
class Blocked:
    pid: int
    chid: int = -1
    scoid: int = -1
    coid: int = -1


@dataclass
class Sample:
    round: int
    t_ns: int
    pid: int
    tid: int
    comm: str
    state: str
    regs: dict[str, int]
    stack_addr: int
    stack: bytes
    prio: int = -1
    cpu: int = -1
    ipinval: bool = False
    blocked: Blocked | None = None
    cc: int = 0              # ClockCycles at the start of this thread's sample
    cc_read: int = 0         # ClockCycles just after the held thread's state was read
    held_state: str = ""     # state read while held (blocking info is frozen then)


@dataclass
class Profile:
    meta: dict = field(default_factory=dict)
    maps: dict[int, list[Mapping]] = field(default_factory=dict)   # pid -> mappings (latest)
    comms: dict[int, str] = field(default_factory=dict)
    samples: list[Sample] = field(default_factory=list)
    hints: list[dict] = field(default_factory=list)
    truncated: bool = False

    @property
    def arch(self) -> str:
        return self.meta.get("arch", "x86_64")


def parse_records(lines: Iterable[str]) -> Profile:
    prof = Profile()
    pending = None   # a line that did not parse; only the last line of a file may be cut (read as a stream)
    stacks: dict[bytes, bytes] = {}   # blocked threads repeat the same stack round after round
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        if pending:
            raise ValueError(f"line {pending[0]}: bad JSON: {pending[1]}")
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as e:
            if not line.endswith("}"):
                pending = (n, e)
                continue
            raise ValueError(f"line {n}: bad JSON: {e}") from None
        if not isinstance(rec, dict):
            raise ValueError(f"line {n}: not a record")
        try:
            kind = rec.get("type")
            if kind == "meta":
                prof.meta = rec
            elif kind == "maps":
                pid = int(rec["pid"])
                prof.maps[pid] = [
                    Mapping(_addr(m["start"]), _addr(m["end"]), _addr(m.get("offset", 0)), m["path"], m.get("perm", "r-x"),
                            _addr(m["debug_vaddr"]) if "debug_vaddr" in m else None, m.get("build_id", ""))
                    for m in rec["maps"]
                ]
                if rec.get("comm"):
                    prof.comms[pid] = rec["comm"]
            elif kind == "sample":
                stack = rec.get("stack") or {}
                b = rec.get("blocked")
                prof.samples.append(Sample(
                    round=int(rec.get("round", 0)),
                    t_ns=int(rec.get("t_ns", 0)),
                    pid=int(rec["pid"]),
                    tid=int(rec["tid"]),
                    comm=rec.get("comm") or prof.comms.get(int(rec["pid"]), str(rec["pid"])),
                    state=rec.get("state", "UNKNOWN"),
                    regs={k: _addr(v) for k, v in (rec.get("regs") or {}).items()},
                    stack_addr=_addr(stack.get("addr", "0x0")),
                    stack=stacks.setdefault(raw := base64.b64decode(stack.get("b64", "")), raw),   # equal stacks share one copy
                    prio=int(rec.get("prio", -1)),
                    cpu=int(rec.get("cpu", -1)),
                    ipinval=bool(rec.get("ipinval", False)),
                    blocked=Blocked(int(b["pid"]), int(b.get("chid", -1)), int(b.get("scoid", -1)), int(b.get("coid", -1))) if b else None,
                    cc=int(rec.get("cc", 0)), cc_read=int(rec.get("cc_read", rec.get("cc", 0))), held_state=rec.get("held_state", ""),
                ))
            elif kind == "server_hint":
                prof.hints.append(rec)
        except (KeyError, TypeError, ValueError, AttributeError) as e:   # a damaged record: say where
            raise ValueError(f"line {n}: bad record: {e!r}") from None
        # unknown record types are ignored on purpose (forward compatibility)
    if pending:
        # a file cut while it was written (sampler killed, disk full): keep what is complete, and say so
        prof.truncated = True
        print(f"qperf: warning: the last line ({pending[0]}) is incomplete and was skipped", file=sys.stderr)
    return prof


def load(path: str) -> Profile:
    with open(path, encoding="utf-8", errors="replace") as f:   # a cut UTF-8 name must not make the file unreadable
        return parse_records(f)


def iter_rounds(samples: list[Sample]) -> Iterator[tuple[int, list[Sample]]]:
    by: dict[int, list[Sample]] = {}
    for s in samples:
        by.setdefault(s.round, []).append(s)
    for r in sorted(by):
        yield r, by[r]
