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
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..config import Config
from ..adapters import fsio
from ..infra import git as G
from . import pins as PN

_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f" + chr(0x2028) + chr(0x2029) + "]+")


@dataclass(frozen=True)
class FileDiff:
    """One pin file's change: lines added and removed, the changed lines (``+x`` / ``-y``, all
    of them: `evidence_lines` bounds what is shown) and a note (``binary``, ``new file``)."""

    path: str
    added: int
    removed: int
    lines: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class Preview:
    diffs: tuple[FileDiff, ...] = ()
    #: Why the diff could not be computed ("" = it was).
    unavailable: str = ""


class Previewer(Protocol):
    def preview(
        self, repo: Path, cfg: Config, *, only: str, recipes: list[Any] | None = None
    ) -> Preview: ...


def flat(text: object, chars: int) -> str:
    one = " ".join(_CONTROL.sub(" ", "" if text is None else str(text)).split())
    return one if len(one) <= chars else one[:chars].rstrip() + " ..."


def evidence_lines(
    preview: Preview, *, items: Sequence[str], max_lines: int, chars: int
) -> list[str]:
    """The request lines: the claimed item(s), a diffstat per file, the first changed lines."""
    out = [
        "  work item (the agent's own claim): "
        + (", ".join(flat(i, chars) for i in items[:5]) if items else "none held")
    ]
    if preview.unavailable:
        out.append(f"  diff unavailable: {flat(preview.unavailable, chars)}")
        return out
    if not preview.diffs:
        out.append("  diff: the regeneration would change no pin file")
        return out
    total_a = sum(d.added for d in preview.diffs)
    total_r = sum(d.removed for d in preview.diffs)
    out.append(f"  diff: {len(preview.diffs)} file(s), +{total_a} -{total_r}")
    budget = max(max_lines, 0)
    for d in preview.diffs:
        note = f" ({flat(d.note, chars)})" if d.note else ""
        out.append(f"    {flat(d.path, chars)}  +{d.added} -{d.removed}{note}")
        shown = d.lines[:budget]
        budget -= len(shown)
        out.extend(f"      {flat(ln, chars)}" for ln in shown)
        if len(d.lines) > len(shown):
            out.append(f"      ({len(d.lines) - len(shown)} more changed lines)")
    return out


def diff_text(path: str, old: bytes | None, new: bytes | None) -> FileDiff | None:
    """The change of one file between ``old`` and ``new`` (None = unchanged)."""
    if old == new:
        return None
    note = "new file" if old is None else "deleted" if new is None else ""
    try:
        a = (old or b"").decode("utf-8").splitlines()
        b = (new or b"").decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return FileDiff(path, 0, 0, (), "binary file changed")
    changed = [
        ln
        for ln in difflib.unified_diff(a, b, lineterm="", n=0)
        if ln[:1] in "+-" and not ln.startswith(("+++", "---"))
    ]
    return FileDiff(
        path,
        sum(1 for ln in changed if ln[0] == "+"),
        sum(1 for ln in changed if ln[0] == "-"),
        tuple(changed),
        note,
    )


def _expand(root: Path, files: Sequence[str]) -> list[str]:
    out: list[str] = []
    for f in files:
        p = root / f
        out += sorted(str(q.relative_to(root)) for q in p.rglob("*") if q.is_file()) if p.is_dir() else [f]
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


def diff_trees(repo: Path, scratch: Path, files: Sequence[str]) -> tuple[FileDiff, ...]:
    names = sorted(set(_expand(repo, files)) | set(_expand(scratch, files)))
    found = (diff_text(n, _read(repo / n), _read(scratch / n)) for n in names)
    return tuple(d for d in found if d is not None)


def _copy_tree(repo: Path, cfg: Config, scratch: Path) -> str:
    """Copy the tree's tracked and unignored files (not `.ddflow/` beyond the recipes file) into
    ``scratch``; "" when done, else why not."""
    listed = G.run(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if not listed.ok:
        return "git could not list the tree"
    for rel in (x for x in listed.out.split("\0") if x):
        if rel.startswith(".ddflow/") and rel != cfg.pins.recipes_file:
            continue
        src = repo / rel
        if src.is_file():
            (scratch / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, scratch / rel, follow_symlinks=False)
    G.run(scratch, "init", "-q")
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
        self, repo: Path, cfg: Config, *, only: str, recipes: list[Any] | None = None
    ) -> Preview:
        try:
            chosen = recipes if recipes is not None else PN.load_recipes(repo, cfg)
        except ValueError as exc:
            return Preview(unavailable=str(exc))
        chosen = [r for r in chosen if not only or r.name == only]
        with fsio.TemporaryDirectory(prefix="ddflow-preview-") as tmp:
            return self._run(repo, cfg, only, chosen, Path(tmp))

    @staticmethod
    def _run(repo: Path, cfg: Config, only: str, chosen: list[Any], scratch: Path) -> Preview:
        try:
            if why := _copy_tree(repo, cfg, scratch):
                return Preview(unavailable=why)
            rep = PN.regenerate(scratch, cfg, only=only, recipes=chosen)
            if why := _trouble(rep):
                return Preview(unavailable=why)
            return Preview(diff_trees(repo, scratch, [f for r in chosen for f in r.files]))
        except OSError as exc:
            return Preview(unavailable=str(exc))
