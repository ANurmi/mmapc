"""Source-file instances: used by semantics (`replicated-start`) and by the targets that emit
portable offsets (C, SV).

An *instance* is one splice of a source file's regions into the map: a region starts a new
instance when it is written in a different file than its parent, and its same-file
descendants join it. Siblings spliced from one include share an instance. A file with more
than one instance (directly, or through a replicated ancestor file) is *replicated*. Since
`start` is always absolute, a replicated file may not contain any (`replicated-start`): its
regions are placed implicitly, so targets can describe them once, as offsets from the start of
the region each instance is included under (0 at the top level).

`collect` needs only the region tree, so it can run before layout; `Instance.base` and
offsets need resolved starts.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .diagnostics import Diagnostics
from .model import MemoryMap, Region


@dataclass
class Instance:
    """One splice of a source file's regions into the map."""

    parent: Region | None  # region the file is included under; None at the top level
    entries: list[tuple[int, Region]] = field(default_factory=list)  # (depth, region)

    @property
    def base(self) -> int:
        return self.parent.start if self.parent else 0

    def local_path(self, r: Region) -> tuple[str, ...]:
        return r.path[len(self.parent.path) if self.parent else 0 :]


@dataclass
class Instances:
    """Every source file's instances, in map order, and which files are replicated."""

    by_file: dict[Path, list[Instance]]
    replicated: set[Path]
    of: dict[int, Instance]  # id(region) -> its instance
    # Per replicated file: ids that repeat within one instance (qualified locally).
    local_ambiguous: dict[Path, set[str]]

    def is_replicated(self, r: Region) -> bool:
        return r.loc.path in self.replicated

    def offset(self, r: Region) -> int:
        """Start of `r` relative to its instance's base."""
        return r.start - self.of[id(r)].base

    def local_name(self, r: Region) -> tuple[str, ...]:
        """Name of a replicated region within its file: its id, or its path below the
        include point when the id repeats within one instance."""
        if r.id in self.local_ambiguous[r.loc.path]:
            return self.of[id(r)].local_path(r)
        return (r.id,)

    def emitted(self, src: Path) -> list[tuple[int, Region]]:
        """The entries that describe `src`: all of them, or the first instance's if the file
        is replicated."""
        insts = self.by_file[src]
        if src in self.replicated:
            return insts[0].entries
        return [e for inst in insts for e in inst.entries]


def collect(mm: MemoryMap) -> Instances:
    by_file: dict[Path, list[Instance]] = {src: [] for src in mm.files}

    def walk(regions: list[Region], parent: Region | None, inst: Instance | None, depth: int):
        for r in regions:
            src = r.loc.path
            if parent is None or parent.loc.path != src:
                # Siblings spliced from the same include share an instance.
                prev = by_file[src][-1] if by_file[src] else None
                cur = prev if prev is not None and prev.parent is parent else None
                if cur is None:
                    cur = Instance(parent)
                    by_file[src].append(cur)
                d = 0
            else:
                cur, d = inst, depth
            cur.entries.append((d, r))
            walk(r.children, r, cur, d + 1)

    walk(mm.regions, None, None, 0)
    replicated = {src for src, insts in by_file.items() if len(insts) > 1}
    of = {id(r): inst for insts in by_file.values() for inst in insts for _, r in inst.entries}
    local_ambiguous = {
        src: {i for i, n in Counter(r.id for _, r in by_file[src][0].entries).items() if n > 1}
        for src in replicated
    }
    return Instances(by_file, replicated, of, local_ambiguous)


def check_replicas(
    insts: Instances,
    diags: Diagnostics,
    code: str,
    describe: Callable[[Region, Instance], str],
) -> None:
    """Report (as `code`) each replicated file whose instances lay out its regions
    differently. `describe(r, inst)` renders what must match, e.g. `+0x10`; instances
    match when it gives the same text for every region."""
    for src, file_insts in insts.by_file.items():
        if src not in insts.replicated:
            continue
        first, *rest = file_insts
        want = [describe(r, first) for _, r in first.entries]
        for inst in rest:
            got = [describe(r, inst) for _, r in inst.entries]
            if got == want:
                continue
            k = next(k for k, (g, w) in enumerate(zip(got, want, strict=True)) if g != w)
            ref, bad = first.entries[k][1], inst.entries[k][1]
            diags.error(
                code,
                f"'{src.name}' is included more than once but its regions are not at the "
                f"same offsets: '{ref.qualname}' is at {want[k]} and "
                f"'{bad.qualname}' at {got[k]}",
                bad.at("id"),
                [(ref.at("id"), f"'{ref.qualname}' defined here")],
            )
            break
