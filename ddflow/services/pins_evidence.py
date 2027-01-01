"""What a `pins regenerate` approval request shows the person (PIN-request-evidence).

The operator's consent for re-recording a pin used to be blind: no item, no diff, no reason.
This module computes the diff a regeneration WOULD write, in a scratch copy of the tree and
before anything is filed, and renders it as bounded, control-free request lines. The previewer
is a port (`Previewer`): the default `ScratchPreviewer` copies the tree and runs the recipes
there; tests give a fake. A preview that cannot run says so (`Preview.unavailable`) and never
blocks the request; nothing here is part of the approval's digest.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..adapters import fs, fsio
from ..adapters import git as G
from ..config import Config
from . import pins as PN
from . import pins_written as PW

#: The parts of `.ddflow/` that are the log, its blobs and the machine's own state: not copied.
#: The rest (config, recipes, includes) is, so a recipe sees the configuration it will really see.
BULKY = tuple(f".ddflow/{d}/" for d in ("events", "blobs", "worktrees", "local", "jobs"))

_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]+")


@dataclass(frozen=True)
class FileDiff:
    """One pin file's change: lines added and removed, the changed lines (``+x`` / ``-y``, all
    of them: `evidence_lines` bounds what is shown) and a note (``binary``, ``new file``)."""

    path: str
    added: int
    removed: int
    lines: tuple[str, ...] = ()
    note: str = ""
    #: {index of a removed line: index of the added line that took its place, and the reverse}.
    partner: Mapping[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Preview:
    diffs: tuple[FileDiff, ...] = ()
    #: Why the diff could not be computed ("" = it was).
    unavailable: str = ""
    #: {path: SHA-256} of each changed file as the regeneration would leave it (None: deleted).
    after: dict[str, str | None] = field(default_factory=dict)
    #: {path: its content before and after} of each changed file.
    sides: dict[str, tuple[bytes | None, bytes | None]] = field(default_factory=dict)


class Previewer(Protocol):
    def preview(
        self,
        repo: Path,
        cfg: Config,
        *,
        only: str,
        recipes: list[Any] | None = None,
        tick: Any = None,
    ) -> Preview: ...


def flat(text: object, chars: int) -> str:
    one = " ".join(_CONTROL.sub(" ", "" if text is None else str(text)).split())
    return one if len(one) <= chars else one[:chars].rstrip() + " ..."


def evidence_lines(
    preview: Preview,
    *,
    items: Sequence[str],
    max_lines: int,
    chars: int,
    max_files: int = 20,
) -> list[str]:
    """The request lines: the claimed item(s), a diffstat per file, the first changed lines."""
    out = [
        "  work item (the agent's own claim): "
        + (", ".join(flat(i, chars) for i in items[:5]) if items else "none held")
    ]
    return out + diff_lines(preview, max_lines=max_lines, chars=chars, max_files=max_files)


def diff_lines(preview: Preview, *, max_lines: int, chars: int, max_files: int = 20) -> list[str]:
    """The diffstat per file and the changed lines, dealt out fairly and bounded."""
    out: list[str] = []
    if preview.unavailable:
        out.append(f"  diff unavailable: {flat(preview.unavailable, chars)}")
        return out
    if not preview.diffs:
        out.append("  diff: the regeneration would change no pin file")
        return out
    total_a = sum(d.added for d in preview.diffs)
    total_r = sum(d.removed for d in preview.diffs)
    out.append(f"  diff: {len(preview.diffs)} file(s), +{total_a} -{total_r}")
    # the files listed are bounded too (the budget, and at least FILES_SHOWN): a pin set of
    # thousands of files must not make an unbounded request
    listed = preview.diffs[: max(max_lines, max_files)]
    share = _shares([len(d.lines) for d in listed], max_lines)
    unquoted = 0
    for d, n in zip(listed, share, strict=True):
        note = f" ({flat(d.note, chars)})" if d.note else ""
        out.append(f"    {flat(d.path, chars)}  +{d.added} -{d.removed}{note}")
        out.extend(f"      {_quote(d, i, chars)}" for i in range(n))
        if len(d.lines) > n:
            out.append(f"      ({len(d.lines) - n} more changed lines)")
        unquoted += 1 if d.lines and n == 0 else 0
    if len(preview.diffs) > len(listed):
        out.append(f"  ({len(preview.diffs) - len(listed)} more changed file(s) not listed)")
    if unquoted:
        out.append(
            f"  ({unquoted} changed file(s) not quoted: the [pins].evidence_lines budget is spent)"
        )
    return out


def _same(a: str, b: str) -> int:
    """How many first characters ``a`` and ``b`` share."""
    pairs = enumerate(zip(a, b, strict=False))
    return next((i for i, (x, y) in pairs if x != y), min(len(a), len(b)))


def _quote(d: FileDiff, i: int, chars: int) -> str:
    """Changed line ``i``. When it or the line it replaced is longer than ``chars``: a window around
    their first difference, and how much of the line differs, so a change far into a long line
    never looks like none (B2e4e36d454)."""
    line = flat(d.lines[i], chars)
    if i not in d.partner:
        return line
    sign, own = d.lines[i][0], flat(d.lines[i][1:], len(d.lines[i]))
    peer = d.lines[d.partner[i]]
    other = flat(peer[1:], len(peer))
    if max(len(own), len(other)) < chars:
        return line
    if own == other:
        return f"{line} [differs in white space or control characters only]"
    at = _same(own, other)
    same_end = _same(own[at:][::-1], other[at:][::-1])
    start = max(0, at - chars // 3)
    window = own[start : start + chars]
    before, after = "... " if start else "", " ..." if start + chars < len(own) else ""
    size = len(own) - at - same_end
    return (
        f"{sign}{before}{window}{after} "
        f"[differs from character {at + 1}: {size} of {len(own)} characters]"
    )


def _shares(sizes: Sequence[int], budget: int) -> list[int]:
    """How many changed lines each file may quote: the budget dealt out one line at a time to
    every file that still has some, so each changed file shows real lines (a short file shows
    all of its own) and the total stays within ``budget``."""
    got = [0] * len(sizes)
    left = max(budget, 0)
    while left > 0:
        grew = False
        for i, size in enumerate(sizes):
            if left > 0 and got[i] < size:
                got[i] += 1
                left -= 1
                grew = True
        if not grew:
            break
    return got


def diff_text(path: str, old: bytes | None, new: bytes | None) -> FileDiff | None:
    """The change of one file between ``old`` and ``new`` (None = unchanged)."""
    if old == new:
        return None
    note = "new file" if old is None else "deleted" if new is None else ""
    try:
        a = (old or b"").decode("utf-8").splitlines(keepends=True)
        b = (new or b"").decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return FileDiff(path, 0, 0, (), "binary file changed")
    # the first two lines are the file headers, the `@@` lines hunk headers: positional, so a
    # content line that itself starts with `--` or `++` is kept
    body = list(difflib.unified_diff(a, b, lineterm="", n=0))[2:]
    changed = [_shown(ln) for ln in body if ln[:1] in "+-"]
    partner: dict[int, int] = {}
    gone, came = [], []  # the removed and added lines of one hunk, by their index in `changed`
    n = 0
    for ln in [*body, "@@"]:
        if ln[:1] in "+-":
            (gone if ln[0] == "-" else came).append(n)
            n += 1
            continue
        for a_line, b_line in zip(gone, came, strict=False):
            partner[a_line], partner[b_line] = b_line, a_line
        gone, came = [], []
    return FileDiff(
        path,
        sum(1 for ln in changed if ln[0] == "+"),
        sum(1 for ln in changed if ln[0] == "-"),
        tuple(changed),
        note,
        partner,
    )


def _shown(line: str) -> str:
    """A diff line without its terminator; a last line that had none says so, so a change of
    only the end-of-file newline is visible."""
    text = line.rstrip("\r\n")
    return text if line != text else text + " [no newline at end of file]"


def _expand(root: Path, files: Sequence[str]) -> list[str]:
    out: list[str] = []
    for f in files:
        p = root / f
        out += (
            sorted(str(q.relative_to(root)) for q in p.rglob("*") if q.is_file())
            if p.is_dir()
            else [f]
        )
    return out


def _read(path: Path) -> bytes | None:
    """The bytes, None for a file that is not there; any other failure is raised (a pin file
    that cannot be read must make the preview unavailable, never read as absent)."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OSError(f"cannot read {path.name}: {exc}") from exc


def changed(
    repo: Path, scratch: Path, files: Sequence[str]
) -> dict[str, tuple[bytes | None, bytes | None]]:
    """{path: content in ``repo`` and in ``scratch``} of the ``files`` that differ."""
    names = sorted(set(_expand(repo, files)) | set(_expand(scratch, files)))
    both = ((n, (_read(repo / n), _read(scratch / n))) for n in names)
    return {n: pair for n, pair in both if pair[0] != pair[1]}


def diffs_of(sides: Mapping[str, tuple[bytes | None, bytes | None]]) -> tuple[FileDiff, ...]:
    found = (diff_text(n, *pair) for n, pair in sides.items())
    return tuple(d for d in found if d is not None)


def _copy_tree(repo: Path, cfg: Config, scratch: Path) -> str:
    """Copy the tree's tracked and unignored files (`.ddflow/` without its log, blobs and local state) into
    ``scratch``; "" when done, else why not."""
    listed = G.files(repo, "all")
    if listed is None:
        return "git could not list the tree"
    for rel in listed:
        if rel.startswith(BULKY) and rel != cfg.pins.recipes_file:
            continue
        src = repo / rel
        if src.is_file():
            (scratch / rel).parent.mkdir(parents=True, exist_ok=True)
            fs.DEFAULT.copy_file(src, scratch / rel)  # a symlink becomes a regular file
    G.init_repo(scratch)
    return ""


def _trouble(rep: Any) -> str:
    """Why a scratch regeneration cannot be trusted ("" when it can)."""
    if rep.problem:
        return str(rep.problem)
    bad = [p for p in rep.pins if p.error or p.unavailable]
    return "; ".join(f"{p.name}: {p.error or p.unavailable}" for p in bad)[:300]


class ScratchPreviewer:
    """Runs the recipes in a throw-away copy of the tree and diffs the pin files against the
    real ones; the real tree is never written."""

    def preview(
        self,
        repo: Path,
        cfg: Config,
        *,
        only: str,
        recipes: list[Any] | None = None,
        tick: Any = None,
    ) -> Preview:
        """``tick`` is the caller's lease heartbeat `(fn, seconds)`: a recipe suite runs for
        minutes, and the agent that is waiting on it must keep its leases."""
        try:
            chosen = recipes if recipes is not None else PN.load_recipes(repo, cfg)
        except ValueError as exc:
            return Preview(unavailable=str(exc))
        chosen = [r for r in chosen if not only or r.name == only]
        try:
            with fsio.TemporaryDirectory(prefix="ddflow-preview-") as tmp:
                return self._run(repo, cfg, only, chosen, Path(tmp), tick)
        except OSError as exc:  # no temp dir, or it could not be removed: said, never raised
            return Preview(unavailable=f"scratch directory: {exc}")

    @staticmethod
    def _run(
        repo: Path, cfg: Config, only: str, chosen: list[Any], scratch: Path, tick: Any = None
    ) -> Preview:
        try:
            if why := _copy_tree(repo, cfg, scratch):
                return Preview(unavailable=why)
            rep = PN.regenerate(scratch, cfg, only=only, recipes=chosen, tick=tick)
            if why := _trouble(rep):
                return Preview(unavailable=why)
            files = [f for r in chosen for f in r.files]
            sides = changed(repo, scratch, files)
            return Preview(diffs_of(sides), after=PW.snapshot(scratch, [*sides]), sides=sides)
        except OSError as exc:
            return Preview(unavailable=str(exc))
