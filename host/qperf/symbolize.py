"""Turn frames into readable names: function name if known, otherwise module+offset."""

from __future__ import annotations

import os
import shutil
import subprocess
from functools import lru_cache

from .elfinfo import ElfCache
from .unwind import Frame


@lru_cache(maxsize=None)
def _have_cxxfilt() -> str | None:
    return shutil.which("c++filt")


def demangle_all(names: list[str]) -> dict[str, str]:
    mangled = sorted({n for n in names if n.startswith("_Z")})
    if not mangled or not _have_cxxfilt():
        return {}
    out = subprocess.run([_have_cxxfilt()], input="\n".join(mangled), capture_output=True, text=True).stdout.splitlines()
    return dict(zip(mangled, out)) if len(out) == len(mangled) else {}


class Symbolizer:
    def __init__(self, cache: ElfCache, show_offsets: bool = False):
        self.cache = cache
        self.show_offsets = show_offsets

    def name(self, f: Frame) -> str:
        if f.module is None:
            return f"[unknown 0x{f.pc:x}]"
        base = os.path.basename(f.module)
        elf = self.cache.get(f.module)
        if elf is None and f.module in self.cache.mismatched:
            return f"[{base}: build-id mismatch]"
        if elf is None or f.vaddr is None:
            return f"[{base}]"
        sym, off = elf.symbolize(f.vaddr)
        if sym is None and f.via in ("top", "signal"):   # exact pcs (not return addresses)
            # an exact pc just past a function's last instruction (a thread inside a final kernel call) belongs to it
            s1, o1 = elf.symbolize(f.vaddr - 1)
            if s1 is not None:
                sym, off = s1, o1 + 1
        if sym is None:
            return f"{base}+0x{off:x}"     # off = function start (FDE) when known
        return f"{sym}+0x{off:x}" if self.show_offsets else sym
