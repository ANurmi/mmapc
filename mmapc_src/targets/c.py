"""C header target: one header per source file, mirroring the include structure.

`src/top.yml` -> `top.h`, `src/core.yml` -> `core.h`, and so on. A header `#include`s the
headers of the files its source includes.

A source file that is instantiated once gets absolute base addresses:

    #define <ID>_BASE 0x...UL  /* <name> */

with <ID> the region id in upper case. Ids need only be unique among siblings; an id used by
more than one of these regions is qualified with its hierarchy (`periph.uart` ->
`PERIPH_UART_BASE`).

A source file that is instantiated more than once (included under several parents, directly
or through a file that is itself replicated) gets one set of offsets instead, relative to the
start of the region it is included under (or to 0 at the top level):

    #define <FILE>_<ID>_OFFS 0x...UL  /* <name> */

with <FILE> the source file stem, so `uart.yml` included under `uart0` and `uart1` gives
`UART_REG0_OFFS`, and an address is `UART1_BASE + UART_REG0_OFFS`. The including header only
holds the instance bases; addresses inside a replicated file are never resolved. <ID> is
qualified only by the path below the include point, and only if the id repeats within one
instance. Offsets are padded to the widest offset in their header. All instances must place
the file's regions at the same offsets (`c-replica-mismatch` otherwise).

A top-level region (of its instance) whose children are written in the same file gets its own
paragraph, with those descendants directly below it. Macro names that collide anywhere in the
generated headers are reported as errors (`c-name-clash`).
"""

from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ..diagnostics import Diagnostics
from ..model import MemoryMap, Region
from .options import TargetOptions

_U32_MAX = 0xFFFF_FFFF


def _literal(value: int, width: int) -> str:
    return f"0x{value:0{width}X}" + ("ULL" if value > _U32_MAX else "UL")


def _comment(text: str) -> str:
    return text.replace("*/", "* /")


def _ident(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", text).upper()


def _guard(rel: PurePosixPath) -> str:
    return "MMAPC_" + _ident(str(rel))


@dataclass
class _Instance:
    """One splice of a source file's regions into the map."""

    parent: Region | None  # region the file is included under; None at the top level
    entries: list[tuple[int, Region]] = field(default_factory=list)  # (depth, region)

    @property
    def base(self) -> int:
        return self.parent.start if self.parent else 0

    def local_path(self, r: Region) -> tuple[str, ...]:
        return r.path[len(self.parent.path) if self.parent else 0 :]


def _instances(mm: MemoryMap) -> dict[Path, list[_Instance]]:
    """Each source file's instances, in map order. A region starts a new instance when it is
    written in a different file than its parent; its same-file descendants join that one."""
    out: dict[Path, list[_Instance]] = {src: [] for src in mm.files}

    def walk(regions: list[Region], parent: Region | None, inst: _Instance | None, depth: int):
        for r in regions:
            src = r.loc.path
            if parent is None or parent.loc.path != src:
                # Siblings spliced from the same include share an instance.
                cur = out[src][-1] if out[src] and out[src][-1].parent is parent else None
                if cur is None:
                    cur = _Instance(parent)
                    out[src].append(cur)
                d = 0
            else:
                cur, d = inst, depth
            cur.entries.append((d, r))
            walk(r.children, r, cur, d + 1)

    walk(mm.regions, None, None, 0)
    return out


def generate(mm: MemoryMap, diags: Diagnostics, opts: TargetOptions) -> dict[PurePosixPath, str]:
    width = (mm.address_bits + 3) // 4
    sources = list(mm.files)
    root = Path(os.path.commonpath([p.parent for p in sources]))

    def header_of(src: Path) -> PurePosixPath:
        return PurePosixPath(src.relative_to(root).with_suffix(".h").as_posix())

    instances = _instances(mm)
    replicated = {src for src, insts in instances.items() if len(insts) > 1}

    # Absolute regions: qualified with their full path when the id repeats among them.
    instance_of = {
        id(r): inst for insts in instances.values() for inst in insts for _, r in inst.entries
    }
    absolute = [
        r
        for src in sources
        if src not in replicated
        for inst in instances[src]
        for _, r in inst.entries
    ]
    abs_counts = Counter(r.id for r in absolute)
    # Replicated regions: qualified with their path below the include point when the id
    # repeats within the instance. Only the first instance is emitted.
    local_ambiguous = {
        src: {i for i, n in Counter(r.id for _, r in instances[src][0].entries).items() if n > 1}
        for src in replicated
    }

    def macro(r: Region) -> str:
        src = r.loc.path
        if src in replicated:
            path = instance_of[id(r)].local_path(r) if r.id in local_ambiguous[src] else (r.id,)
            return f"{_ident(src.stem)}_{'_'.join(path).upper()}_OFFS"
        path = r.path if abs_counts[r.id] > 1 else (r.id,)
        return "_".join(path).upper() + "_BASE"

    def value(r: Region, inst: _Instance) -> int:
        return r.start - inst.base if r.loc.path in replicated else r.start

    # Every instance of a replicated file must lay its regions out identically.
    for src in sources:
        if src not in replicated:
            continue
        first, *rest = instances[src]
        want = [value(r, first) for _, r in first.entries]
        for inst in rest:
            got = [value(r, inst) for _, r in inst.entries]
            if got != want:
                k = next(k for k, (g, w) in enumerate(zip(got, want, strict=True)) if g != w)
                ref, bad = first.entries[k][1], inst.entries[k][1]
                diags.error(
                    "c-replica-mismatch",
                    f"'{src.name}' is included more than once but its regions are not at the "
                    f"same offsets: '{ref.qualname}' is at +0x{value(ref, first):X} and "
                    f"'{bad.qualname}' at +0x{value(bad, inst):X}",
                    bad.at("id"),
                    [(ref.at("id"), f"'{ref.qualname}' defined here")],
                )
                break

    # Macro names must be unique across all headers.
    emitted = [r for src in sources for inst in instances[src][:1] for _, r in inst.entries]
    by_macro: dict[str, Region] = {}
    for r in emitted:
        name = macro(r)
        if name in by_macro:
            other = by_macro[name]
            diags.error(
                "c-name-clash",
                f"regions '{other.qualname}' and '{r.qualname}' both map to C macro '{name}'",
                r.at("id"),
                [(other.at("id"), f"'{other.qualname}' defined here")],
            )
        else:
            by_macro[name] = r

    # Header names must be unique (e.g. a.yml and a.yaml would both become a.h).
    by_header: dict[PurePosixPath, Path] = {}
    for src in sources:
        h = header_of(src)
        if h in by_header:
            diags.error(
                "c-file-clash",
                f"sources '{by_header[h].name}' and '{src.name}' would both generate '{h}'",
                None,
            )
        by_header.setdefault(h, src)

    if diags.errors:
        return {}

    out: dict[PurePosixPath, str] = {}
    for src in sources:
        rel = header_of(src)
        guard = _guard(rel)
        lines = [
            f"/* Generated by mmapc from {src.relative_to(root).as_posix()}. Do not edit. */",
            f"#ifndef {guard}",
            f"#define {guard}",
        ]
        if mm.files[src]:
            lines.append("")
            for inc in mm.files[src]:
                target = PurePosixPath(
                    os.path.relpath(header_of(inc), rel.parent).replace(os.sep, "/")
                )
                lines.append(f'#include "{target}"')

        insts = instances[src]
        entries = insts[0].entries if insts else []
        if src in replicated:
            bases = list(dict.fromkeys(macro(i.parent) if i.parent else "0" for i in insts))
            lines += ["", f"/* Offsets from the base of each instance: {', '.join(bases)}. */"]
        name_w = max([0] + [len(macro(r)) for _, r in entries])
        # Offsets are padded to the widest one in this header; addresses to the address width.
        lit_w = width
        if src in replicated:
            lit_w = max(len(f"{value(r, insts[0]):X}") for _, r in entries)

        def paragraph(r: Region, src: Path = src) -> bool:  # children written in this file
            return any(c.loc.path == src for c in r.children)

        prev_top: Region | None = None
        for i, (depth, r) in enumerate(entries):
            # Blank line before the first entry and around top-level regions with children.
            if i == 0:
                lines.append("")
            if depth == 0:
                if prev_top is not None and (paragraph(r) or paragraph(prev_top)):
                    lines.append("")
                prev_top = r
            lit = _literal(value(r, insts[0]), lit_w)
            lines.append(f"#define {macro(r):<{name_w}} {lit}  /* {_comment(r.name)} */")
        lines += ["", f"#endif /* {guard} */", ""]
        out[rel] = "\n".join(lines)
    return out
