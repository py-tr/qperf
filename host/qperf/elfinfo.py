"""Per-ELF data the host needs: load segments, function symbols and the .eh_frame unwind table.

Paths in samples are target paths (e.g. /usr/lib/libc.so.6 on QNX). A `SymbolPath` maps them to host copies
(the SDP's $QNX_TARGET/<arch>/..., or a sysroot pulled from the target). Debug `.sym` files can be added as an
extra source of symbols.
"""

from __future__ import annotations

import bisect
import os
from dataclasses import dataclass
from functools import lru_cache

from io import BytesIO

from elftools.dwarf.callframe import FDE, CallFrameInfo
from elftools.dwarf.structs import DWARFStructs
from elftools.elf.elffile import ELFFile
from elftools.elf.sections import SymbolTableSection


@dataclass
class Segment:
    vaddr: int
    offset: int
    filesz: int
    memsz: int


@dataclass
class UnwindRow:
    pc: int
    cfa_reg: int | None      # DWARF register number, None if the CFA is a DWARF expression
    cfa_off: int
    rules: dict              # DWARF regno -> (kind, arg); kind in OFFSET, VAL_OFFSET, SAME, UNDEF, OTHER


def read_build_id(elf: ELFFile) -> str | None:
    """GNU build-id as lowercase hex, or None."""
    for sec in elf.iter_sections():
        if sec["sh_type"] != "SHT_NOTE":
            continue
        for note in sec.iter_notes():
            if note["n_type"] == "NT_GNU_BUILD_ID":
                return str(note["n_desc"]).lower()
    return None


class ElfInfo:
    def __init__(self, path: str):
        self.path = path
        self.segments: list[Segment] = []
        self._sym_starts: list[int] = []
        self._syms: list[tuple[int, int, str]] = []   # (start, size, name), sorted
        self._fde_starts: list[int] = []
        self._fdes: list[tuple[int, int, object]] = []  # (start, end, FDE)
        self._decoded: dict[int, tuple[list[UnwindRow], int]] = {}
        self.ra_reg = 16
        with open(path, "rb") as f:
            elf = ELFFile(f)
            self.machine = elf["e_machine"]
            for seg in elf.iter_segments():
                if seg["p_type"] == "PT_LOAD":
                    self.segments.append(Segment(seg["p_vaddr"], seg["p_offset"], seg["p_filesz"], seg["p_memsz"]))
            self.plt_ranges = [(s["sh_addr"], s["sh_addr"] + s["sh_size"]) for s in elf.iter_sections()
                               if s.name in (".plt", ".plt.sec", ".plt.got") and s["sh_size"]]
            self.build_id = read_build_id(elf)
            self._load_symbols(elf)
            self._load_cfi(elf)
        self._f = None

    # ---------- symbols ----------
    def _load_symbols(self, elf: ELFFile) -> None:
        seen: dict[int, tuple[int, str]] = {}
        for secname in (".symtab", ".dynsym"):
            sec = elf.get_section_by_name(secname)
            if not isinstance(sec, SymbolTableSection):
                continue
            for sym in sec.iter_symbols():
                if sym["st_info"]["type"] not in ("STT_FUNC", "STT_GNU_IFUNC") or sym["st_value"] == 0:
                    continue
                start = sym["st_value"] & ~1  # strip a Thumb bit if ever present
                if start not in seen or (seen[start][0] == 0 and sym["st_size"]):
                    seen[start] = (sym["st_size"], sym.name)
        self._syms = sorted((s, sz, n) for s, (sz, n) in seen.items())
        self._sym_starts = [s for s, _, _ in self._syms]

    def add_symbols_from(self, path: str) -> None:
        """Merge symbols from a separate debug file (e.g. a QNX .sym file)."""
        with open(path, "rb") as f:
            other = ElfInfo.__new__(ElfInfo)
            other._syms, other._sym_starts = [], []
            other._load_symbols(ELFFile(f))
        merged = {s: (sz, n) for s, sz, n in self._syms}
        for s, sz, n in other._syms:
            merged.setdefault(s, (sz, n))
        self._syms = sorted((s, sz, n) for s, (sz, n) in merged.items())
        self._sym_starts = [s for s, _, _ in self._syms]

    def in_plt(self, vaddr: int) -> bool:
        return any(lo <= vaddr < hi for lo, hi in getattr(self, "plt_ranges", ()))

    def fde_range(self, vaddr: int) -> tuple[int, int] | None:
        i = bisect.bisect_right(self._fde_starts, vaddr) - 1
        if i >= 0:
            start, end, _ = self._fdes[i]
            if start <= vaddr < end:
                return start, end
        return None

    def symbolize(self, vaddr: int) -> tuple[str | None, int]:
        """Return (name, offset). For unnamed code, name is None and offset is the function start (FDE start)
        when known, so all samples in one unnamed function share one flame-graph frame."""
        if self.in_plt(vaddr):
            return "[plt]", vaddr
        fde = self.fde_range(vaddr)
        i = bisect.bisect_right(self._sym_starts, vaddr) - 1
        if i >= 0:
            start, size, name = self._syms[i]
            inside = vaddr < start + size if size else (fde is None or fde[0] <= start)
            if inside:
                return name, vaddr - start
        # unnamed (e.g. a static function in a stripped library): key by its function start if we know it
        return None, fde[0] if fde else vaddr

    # ---------- unwind table ----------
    MAX_FRAME_SECTION = 256 << 20   # a crafted size must not make us read gigabytes

    def _load_cfi(self, elf: ELFFile) -> None:
        """Read the unwind tables from .eh_frame and .debug_frame only (not the other debug sections), each section on
        its own, so a damaged .debug_frame does not discard a good .eh_frame."""
        structs = DWARFStructs(little_endian=elf.little_endian, dwarf_format=32, address_size=elf.elfclass // 8)
        entries = []
        for name, eh in ((".eh_frame", True), (".debug_frame", False)):
            try:
                sec = elf.get_section_by_name(name)
                if sec is None or sec["sh_type"] == "SHT_NOBITS" or sec["sh_size"] > self.MAX_FRAME_SECTION:
                    continue
                if sec["sh_flags"] & 0x800:   # SHF_COMPRESSED: not inflated here
                    continue
                data = sec.data()
                entries += CallFrameInfo(stream=BytesIO(data), size=len(data), address=sec["sh_addr"],
                                         base_structs=structs, for_eh_frame=eh).get_entries()
            except Exception:
                continue
        for e in entries:
            if isinstance(e, FDE):
                start = e.header["initial_location"]
                end = start + e.header["address_range"]
                self._fdes.append((start, end, e))
                self.ra_reg = e.cie.header.get("return_address_register", self.ra_reg)
        self._fdes.sort(key=lambda t: t[0])
        self._fde_starts = [s for s, _, _ in self._fdes]

    def unwind_row(self, vaddr: int) -> tuple[UnwindRow | None, int]:
        """Return the CFI row in effect at vaddr and the return-address register for its CIE."""
        i = bisect.bisect_right(self._fde_starts, vaddr) - 1
        if i < 0:
            return None, self.ra_reg
        start, end, fde = self._fdes[i]
        if not (start <= vaddr < end):
            return None, self.ra_reg
        rows = self._decoded.get(start)
        if rows is None:
            try:   # decoded lazily: one table pyelftools cannot decode must not end the whole report
                rows = (self._decode(fde), fde.cie.header.get("return_address_register", self.ra_reg))
            except Exception:
                rows = ([], self.ra_reg)   # no row: the walk falls back to the no-CFI paths
            self._decoded[start] = rows
        table, ra = rows
        best = None
        for row in table:
            if row.pc <= vaddr:
                best = row
            else:
                break
        return best, ra

    @staticmethod
    def _decode(fde) -> list[UnwindRow]:
        out = []
        for r in fde.get_decoded().table:
            cfa = r["cfa"]
            rules = {}
            for k, v in r.items():
                if isinstance(k, int):
                    t = v.type
                    if t == "OFFSET":
                        rules[k] = ("OFFSET", v.arg)
                    elif t == "VAL_OFFSET":
                        rules[k] = ("VAL_OFFSET", v.arg)
                    elif t == "SAME_VALUE":
                        rules[k] = ("SAME", None)
                    elif t == "UNDEFINED":
                        rules[k] = ("UNDEF", None)
                    else:
                        rules[k] = ("OTHER", None)
            out.append(UnwindRow(r["pc"], cfa.reg if cfa.expr is None else None, cfa.offset or 0, rules))
        return out

    # ---------- address translation ----------
    def file_to_vaddr(self, file_off: int) -> int | None:
        for s in self.segments:
            if s.offset <= file_off < s.offset + max(s.filesz, 1):
                return file_off - s.offset + s.vaddr
        return None


class SymbolPath:
    """Resolve target paths to host files: try each root (sysroot) in order, then the path itself."""

    LIB_DIRS = ("", "lib", "usr/lib", "proc/boot", "usr/lib/dll")

    def __init__(self, roots: list[str] | None = None, sym_dirs: list[str] | None = None, allow_host: bool = False):
        self.roots = roots or []
        self.sym_dirs = sym_dirs or []
        self.allow_host = allow_host

    @staticmethod
    def _safe_parts(target_path: str) -> list[str] | None:
        """The parts of a target path, or None if it could leave a root ('..', a drive or share, NUL)."""
        parts = [x for x in target_path.replace("\\", "/").split("/") if x not in ("", ".")]
        if not parts or any(x == ".." or ":" in x or "\0" in x for x in parts):
            return None
        return parts

    def find(self, target_path: str) -> str | None:
        parts = self._safe_parts(target_path)
        if parts is None:
            return None
        rel = os.path.join(*parts)
        base = parts[-1]
        for r in self.roots:
            p = os.path.join(r, rel)
            if os.path.isfile(p):
                return p
            for d in self.LIB_DIRS:   # QNX libs can appear as /proc/boot/x or /usr/lib/x; look in usual places
                p = os.path.join(r, d, base)
                if os.path.isfile(p):
                    return p
        if self.allow_host and os.path.isfile(target_path):
            return target_path
        return None

    def find_sym(self, target_path: str) -> str | None:
        base = os.path.basename(target_path)
        for d in self.sym_dirs:
            for cand in (base + ".sym", base):
                p = os.path.join(d, cand)
                if os.path.isfile(p):
                    return p
        return None


@lru_cache(maxsize=256)
def _elf_by_identity(host_path: str, mtime_ns: int, size: int) -> ElfInfo | None:
    try:
        return ElfInfo(host_path)
    except Exception:
        return None


def _elf_cached(host_path: str) -> ElfInfo | None:
    try:
        st = os.stat(host_path)
    except OSError:
        return None
    return _elf_by_identity(host_path, st.st_mtime_ns, st.st_size)


class ElfCache:
    def __init__(self, sympath: SymbolPath):
        self.sympath = sympath
        self._by_target: dict[str, ElfInfo | None] = {}
        self.expected: dict[str, str] = {}
        self.mismatched: dict[str, tuple[str, str, str]] = {}   # target path -> (host file, its id, expected id)

    def expect(self, target_path: str, build_id: str | None) -> None:
        """Build-id the target reported for this path (from qps). A host file that differs is refused."""
        if build_id:
            self.expected[target_path] = build_id.lower()

    def get(self, target_path: str) -> ElfInfo | None:
        if target_path not in self._by_target:
            host = self.sympath.find(target_path)
            info = _elf_cached(host) if host else None
            want = self.expected.get(target_path)
            if info is not None and want and info.build_id and info.build_id != want:
                # the host copy is not the binary that ran: its names would be wrong, so use none
                self.mismatched[target_path] = (host, info.build_id, want)
                info = None
            if info is not None:
                sym = self.sympath.find_sym(target_path)
                if sym:
                    sid = _elf_cached(sym)
                    if sid is None:
                        self.mismatched[target_path + " (.sym)"] = (sym, "unreadable", want or "-")
                    elif want and sid.build_id and sid.build_id != want:
                        self.mismatched[target_path + " (.sym)"] = (sym, sid.build_id, want)
                    else:
                        try:
                            info.add_symbols_from(sym)
                        except Exception:
                            self.mismatched[target_path + " (.sym)"] = (sym, "unreadable", want or "-")
            self._by_target[target_path] = info
        return self._by_target[target_path]
