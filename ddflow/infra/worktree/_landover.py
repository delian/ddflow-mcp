"""Landing over files that already say what the merge writes (B9fb87286df).

git refuses to merge over an uncommitted file, also when its text is exactly what the merge puts there.
Then nothing can be lost, and the lane that lands the file has no other way: the commit guard refuses a
commit in that checkout without a lease. So when git has refused, and every uncommitted file in its way is
the same as the merge result, content and mode, and so is what is staged of it, the files are moved into
the git folder, the checkout is put to HEAD for them, and the merge runs again. If it fails, each file and
what was staged of it is put back. One file that differs, and nothing is touched.

Killed in between, nothing is lost either: what was moved is in the merge result git wrote, and in
``<git folder>/ddflow-same``.

Ports and adapters: git through its adapter; files are only renamed, never read into memory."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from itertools import count
from pathlib import Path

from ...adapters import git as G
from ..fsio import rmtree
from ._inway import (
    Blob,
    _checkout,
    _commit,
    _diff,
    _git,
    _index,
    _is_there,
    _on_disk,
    _stage,
    named,
    written,
)
from ._mergecore import GIT_REFUSED, _overwritten

FOLDER = "ddflow-same"


@dataclass(frozen=True)
class _Same:
    """An uncommitted file: in HEAD, staged, and as the merge writes it (None: no such file)."""

    path: str
    head: Blob | None
    staged: Blob | None
    want: Blob | None


def _judged(tree: Path, source: str) -> tuple[list[_Same], list[str]]:
    """The uncommitted files that merging ``source`` writes or removes: those that are already as it
    leaves them, and the names of the others."""
    result = written(tree, source)[1]
    head, index, want = _commit(tree, "HEAD"), _index(tree), _commit(tree, result)
    same, other = [], []
    for path in sorted(_diff(tree, "HEAD", result)):
        was, staged, there = head.get(path), index.get(path), want.get(path)
        here = _on_disk(tree / path, tree, path, store=False)
        if here == was and staged == was and (here or not _is_there(tree / path)):
            continue
        if here == there and staged in (was, there) and (here or not _is_there(tree / path)):
            same.append(_Same(path, was, staged, there))
        else:
            other.append(path)
    return same, other


def _aside(folder: Path, tree: Path, files: list[_Same]) -> None:
    """Move ``files`` into ``folder`` and give the checkout HEAD's version of each."""
    for f in files:
        if _is_there(tree / f.path):
            to = folder / f.path
            to.parent.mkdir(parents=True, exist_ok=True)
            (tree / f.path).rename(to)
            if _on_disk(to, tree, f.path, store=False) != f.want:
                raise OSError(f"{f.path} was changed in the same moment")
    _checkout(tree, {f.path: f.head for f in files})


def _back(folder: Path, tree: Path, files: list[_Same]) -> str:
    """Put each file and what was staged of it back; "" or what could not be."""
    left = []
    for f in files:
        at, kept = tree / f.path, folder / f.path
        try:
            ours = not _is_there(at) or _on_disk(at, tree, f.path, store=False) == f.head
            if _is_there(kept):
                if not ours:
                    left.append(f"{f.path} was written anew meanwhile, and yours is {kept}")
                    continue
                at.parent.mkdir(parents=True, exist_ok=True)
                kept.replace(at)
            elif f.want is None and ours:  # it was gone before: only HEAD's version came back
                at.unlink(missing_ok=True)
            _stage(tree, {f.path: f.staged})
        except (G.GitError, OSError) as exc:
            left.append(f"{f.path} could not be put back ({exc}); look in {folder}")
    return "; ".join(left)


def _not_landed(tree: Path, files: list[_Same]) -> str:
    """Those of ``files`` that the merge did not leave as it was worked out; "" when all are."""
    off = [f.path for f in files if _on_disk(tree / f.path, tree, f.path, store=False) != f.want]
    return named(off)


def _folder(tree: Path) -> Path:
    """A new folder for one landing; an older one is what a killed landing left."""
    home = Path(_git(tree, "rev-parse", "--absolute-git-dir").out) / FOLDER
    home.mkdir(exist_ok=True)
    for n in count():
        with suppress(FileExistsError):
            (home / str(n)).mkdir()
            return home / str(n)
    raise AssertionError("count() does not end")


def _said(r: G.GitResult, more: str) -> G.GitResult:
    return replace(r, err=f"{r.err or r.out}\n\n{more}")


def _again(
    tree: Path, files: list[_Same], folder: Path, merge: Callable[[], G.GitResult]
) -> tuple[G.GitResult, str]:
    """(what ``merge`` answers with ``files`` out of its way, what could not be put back after a
    failure)."""
    try:
        _aside(folder, tree, files)
        r = merge()
    except (G.GitError, OSError) as exc:
        why = f"not merged: could not land over the files that say what the branch has: {exc}"
        r = G.GitResult(GIT_REFUSED, "", why, attempted=False)
    except BaseException:
        _back(folder, tree, files)  # what it cannot put back stays in the folder
        raise
    return r, "" if r.ok else _back(folder, tree, files)


def over_same(
    tree: Path, source: str, refused: G.GitResult, merge: Callable[[], G.GitResult]
) -> G.GitResult:
    """``refused``, or what ``merge`` answers when git refused only over files of ``tree`` that are
    already what merging ``source`` writes. Inside the checkout's merge lock only."""
    if refused.ok or not _overwritten(refused):
        return refused
    try:
        same, other = _judged(tree, source)
        if other:
            return _said(
                refused, f"Not what the branch has there, or not as staged: {named(other)}."
            )
        if not same:
            return refused
        folder = _folder(tree)
        r, left = _again(tree, same, folder, merge)
        names = named([f.path for f in same])
        if r.ok:
            left = _not_landed(tree, same)
            left = left and f"the merge left another version of {left}; yours is in {folder}"
    except (G.GitError, OSError) as exc:
        return _said(refused, f"Could not tell whether the branch has the same there: {exc}")
    if not left:
        rmtree(folder)
    if not r.ok:
        return _said(r, left) if left else r
    note = f"{tree} had {names} uncommitted, just as the merge writes it: landed over it"
    return replace(r, note="; ".join(filter(None, [note, left])))
