"""Offline stack unwinding from a copied stack window + registers.

Strategy per frame: DWARF CFI from .eh_frame (works on unmodified -O2 binaries without frame pointers); special
cases for PLT stubs and frame-0 code without CFI; a frame-pointer walk only as a sanity-checked last resort.
Every stack records *why* the walk stopped, so the report states unwind quality instead of hiding short stacks.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .elfinfo import ElfCache, ElfInfo
from .sample import Mapping, Sample

ARCH = {
    # dwarf regno for sp, fp, ra column; sample reg names -> dwarf regno
    "x86_64": dict(sp=7, fp=6, ra=16, names={"ip": 16, "sp": 7, "fp": 6, "rbp": 6, "rsp": 7, "rax": 0, "rdx": 1,
                                                 "rcx": 2, "rbx": 3, "rsi": 4, "rdi": 5,
                                                 **{f"r{i}": i for i in range(8, 16)}}),
    "aarch64": dict(sp=31, fp=29, ra=30, names={"sp": 31, "fp": 29, "lr": 30, **{f"x{i}": i for i in range(31)}}),
}

MAX_FRAMES = 128

# QNX 8.0 x86_64 signal context, offsets as in the SDP headers (offsetof):
#   struct _sighandler_info.context (<sys/neutrino.h>)          0x38
#   ucontext_t.uc_mcontext (<ucontext.h>); mcontext_t.cpu first   0x28
#   X86_64_CPU_REGISTERS (<x86_64/context.h>): rdi rsi rdx r10 r8 r9 rax rbx rbp rcx r11 r12 r13 r14 r15, rip, cs,
#   rflags, rsp; keyed below by DWARF register number
SIGINFO_CONTEXT = 0x38
UC_MCONTEXT_CPU = 0x28
X86_64_CPU_REGS = {5: 0x00, 4: 0x08, 1: 0x10, 10: 0x18, 8: 0x20, 9: 0x28, 0: 0x30, 3: 0x38, 6: 0x40, 2: 0x48,
                   11: 0x50, 12: 0x58, 13: 0x60, 14: 0x68, 15: 0x70}
X86_64_CPU_RIP = 0x78
X86_64_CPU_RSP = 0x90


@dataclass
class Frame:
    pc: int
    module: str | None = None
    vaddr: int | None = None     # address inside the ELF (load bias removed)
    via: str = "cfi"             # how we got to this frame: top, cfi, plt, ra-slot, fp


@dataclass
class Stack:
    frames: list[Frame] = field(default_factory=list)
    stop: str = "?"              # why the walk ended


def find_map(maps: list[Mapping], addr: int) -> Mapping | None:
    for m in maps:
        if m.contains(addr):
            return m
    return None


class Unwinder:
    def __init__(self, cache: ElfCache, arch: str = "x86_64"):
        if arch not in ARCH:
            raise ValueError(f"unsupported arch {arch}")
        self.cache = cache
        self.arch = arch
        self.a = ARCH[arch]
        self._memo: dict = {}   # equal samples (a blocked thread, round after round) are unwound once

    def _locate(self, maps, pc, leaf):
        m = find_map(maps, pc)
        if m is None:
            return None, None, None
        elf: ElfInfo | None = self.cache.get(m.path)
        if elf is None:
            return m, None, None
        lookup = pc if leaf else pc - 1   # a return address points after the call
        if m.path.startswith("/proc/boot/") and m.debug_vaddr is not None:
            # boot-image (IFS) files: the map offset is inside the IFS image, not the ELF; MAPDEBUG gives the
            # ELF address of the mapping start instead
            v = lookup - m.start + m.debug_vaddr
        else:
            v = elf.file_to_vaddr(lookup - m.start + m.offset)
        return m, elf, v

    def _pac_mask(self, maps: list[Mapping]) -> int:
        top = max((m.end for m in maps), default=1 << 48)
        return (1 << max(top.bit_length(), 39)) - 1

    def unwind(self, s: Sample, maps: list[Mapping]) -> Stack:
        """The call stack of one sample. Samples with the same process, registers and stack copy give the same
        result, so it is computed once (callers only read the returned Stack)."""
        key = (s.pid, s.ipinval, s.stack_addr, s.stack, tuple(sorted(s.regs.items())))
        st = self._memo.get(key)
        if st is None:
            st = self._memo[key] = self._unwind(s, maps)
        return st

    def _unwind(self, s: Sample, maps: list[Mapping]) -> Stack:
        st = Stack()
        if s.ipinval or ("ip" not in s.regs and "pc" not in s.regs):
            st.stop = "ip-invalid"
            return st
        mem, base = s.stack, s.stack_addr

        def read(addr: int) -> int | None:
            o = addr - base
            if 0 <= o <= len(mem) - 8:
                return struct.unpack_from("<Q", mem, o)[0]
            return None

        def code(addr) -> bool:
            return addr is not None and find_map(maps, addr) is not None

        regs: dict[int, int] = {}
        for k, v in s.regs.items():
            r = self.a["names"].get(k)
            if r is not None:
                regs[r] = v
        pc = s.regs.get("ip", s.regs.get("pc"))
        SP, FP, RA = self.a["sp"], self.a["fp"], self.a["ra"]
        x86 = self.arch == "x86_64"
        pac = self._pac_mask(maps) if not x86 else None
        leaf, via = True, "top"
        for _ in range(MAX_FRAMES):
            m, elf, v = self._locate(maps, pc, leaf)
            if m is None:
                if leaf:
                    st.frames.append(Frame(pc, None, None, via))
                st.stop = "pc-not-mapped"
                return st
            st.frames.append(Frame(pc, m.path, v, via))
            nxt = None
            sp = regs.get(SP)
            if x86 and elf is not None and v is not None and (elf.symbolize(v)[0] or elf.symbolize(v - 1)[0]) == "__signalstub":
                # Signal delivery on x86_64: a signal handler runs inside libc's __signalstub, for which this
                # unwinder has no unwind rule. While in the stub, rsp points at the struct _sighandler_info that
                # the stub passes to SignalReturn() (<sys/neutrino.h>); its `context` member points at the
                # interrupted thread's ucontext_t (<ucontext.h>), whose uc_mcontext.cpu is an
                # X86_64_CPU_REGISTERS (<x86_64/context.h>). The offsets below are those of the SDP 8.0 headers
                # (offsetof). Continue from the interrupted code's exact registers (a leaf pc, not a return address).
                # (v - 1 covers a thread inside the final SignalReturn kernel call: its pc is just past the stub.)
                ctx = read(sp + SIGINFO_CONTEXT) if sp is not None else None
                if ctx is None:
                    st.stop = "signal-context-outside-window"
                    return st
                cpu = ctx + UC_MCONTEXT_CPU
                new = {r: read(cpu + off) for r, off in X86_64_CPU_REGS.items()}
                new = {r: val for r, val in new.items() if val is not None}
                rip, rsp = read(cpu + X86_64_CPU_RIP), read(cpu + X86_64_CPU_RSP)
                if rip is None or rsp is None:
                    st.stop = "signal-context-outside-window"
                    return st
                new[SP] = rsp
                regs, pc, leaf, via = new, rip, True, "signal"
                continue
            if elf is not None and v is not None:
                row, ra_col = elf.unwind_row(v)
                if row is not None and row.cfa_reg is None:
                    # CFA given as a DWARF expression: PLT stubs and signal trampolines
                    if x86 and elf.in_plt(v) and sp is not None and code(read(sp)):
                        new = dict(regs)
                        new[SP] = sp + 8
                        nxt = (read(sp), new, "plt")
                    else:
                        st.stop = "unsupported-cfa-expression"
                        return st
                elif row is not None and row.cfa_reg in regs:
                    cfa = regs[row.cfa_reg] + row.cfa_off
                    new = dict(regs)
                    for reg, (kind, arg) in row.rules.items():
                        if kind == "OFFSET":
                            val = read(cfa + arg)
                            if val is None:
                                if reg == ra_col:
                                    st.stop = "ra-outside-stack-window"
                                    return st
                                # e.g. in an epilogue GCC leaves rules for already-popped registers whose value
                                # lies below the copied window: mark the register unknown instead of failing.
                                new.pop(reg, None)
                                continue
                            new[reg] = val
                        elif kind == "VAL_OFFSET":
                            new[reg] = cfa + arg
                        elif kind == "UNDEF":
                            if reg == ra_col:
                                st.stop = "end-of-stack"      # CFI marks the outermost frame
                                return st
                            new.pop(reg, None)
                        elif kind == "OTHER":                  # EXPRESSION / REGISTER rules: not supported
                            if reg == ra_col:
                                st.stop = "unsupported-cfi"
                                return st
                            new.pop(reg, None)
                    new[SP] = cfa
                    if ra_col in row.rules:
                        ra = new.get(ra_col)
                    elif not x86:
                        ra = regs.get(ra_col)      # aarch64 leaf: return address still in LR
                    else:
                        ra = read(cfa - 8)
                    if ra is None:
                        st.stop = "no-return-address"
                        return st
                    nxt = (ra, new, "cfi")
                elif row is not None:
                    st.stop = "cfa-register-unknown"
                    return st
            if nxt is None and leaf:
                # frame 0 without CFI (e.g. a hand-written kernel-call stub): return address in [sp] / LR
                cand = read(sp) if (x86 and sp is not None) else regs.get(RA)
                if code(cand):
                    new = dict(regs)
                    if x86:
                        new[SP] = sp + 8
                    nxt = (cand, new, "ra-slot")
            if nxt is None:
                fp = regs.get(FP)
                ra, prev_fp = (read(fp + 8), read(fp)) if fp is not None else (None, None)
                if fp is None or sp is None or fp < sp or not code(ra):
                    st.stop = "no-cfi"
                    return st
                new = dict(regs)
                new[SP] = fp + 16
                if prev_fp is None:   # the caller's frame pointer is outside the copied stack: unknown, not None
                    new.pop(FP, None)
                else:
                    new[FP] = prev_fp
                nxt = (ra, new, "fp")
            ra, new, via = nxt
            if ra == 0:
                st.stop = "end-of-stack"
                return st
            if not leaf and new.get(SP, 0) <= regs.get(SP, 0):
                st.stop = "sp-not-increasing"
                return st
            if pac is not None:
                ra &= pac   # strip pointer-authentication bits
            regs, pc, leaf = new, ra, False
        st.stop = "max-frames"
        return st
