"""Save what a worktree holds and nothing else does, before it is removed (CLN-force-any-worktree).

`save` writes one folder under the git-ignored `.ddflow/local/salvage/`:

* ``uncommitted.patch``: `git diff --binary HEAD`, staged and unstaged together;
* ``files/``: every uncommitted, untracked and ignored (beyond caches) file as it was on disk,
  so a conflicted or binary file does not depend on the patch applying;
* ``commits.bundle``: the commits not on the base, and a ref under `refs/ddflow/salvage/`
  that keeps them reachable in the repository;
* ``submodules/<path>/``: the same three for each initialised submodule, whose own repository
  a removal deletes;
* ``tree/``: a tree git cannot read at all, copied whole beyond caches;
* ``MANIFEST.json``: what was measured and how to put each part back.

A part that could not be written raises `SalvageError`: the caller removes nothing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ...core import clock as CK
from ...core.flow import safe_name
from ...infra import fsio
from ...infra import worktree as W
from .loss import Loss, work_files

#: Where the saved folders live, relative to the repository root.
SALVAGE_DIR = ".ddflow/local/salvage"
REF_PREFIX = "refs/ddflow/salvage/"


class SalvageError(RuntimeError):
    """A part of the tree could not be saved: nothing may be removed."""


@dataclass
class Saved:
    """Where the tree's work went: ``dir`` is "" when there was nothing to save."""

    dir: str = ""
    ref: str = ""
    parts: list[str] = field(default_factory=list)


def _copy(src: Path, dst: Path) -> None:
    """One path as it is on disk: a link as a link, a directory with what it holds."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        dst.symlink_to(src.readlink())
    elif src.is_dir():
        for inner in work_files(src, whole=True):
            _copy(inner, dst / inner.relative_to(src))
    elif src.exists():
        fsio.copy_file(src, dst)


def _git(tree: Path, *args: str) -> None:
    r = W.git(tree, *args)
    if not r.ok:
        raise SalvageError(f"git {' '.join(args[:2])} in {tree} failed: {(r.err or r.out).strip()}")


def _save_work(
    tree: Path, dest: Path, names: list[str], tracked: bool, skip: set[str]
) -> list[str]:
    """The patch and the file copies of one repository (the tree, or a submodule in it)."""
    parts: list[str] = []
    if tracked:
        dest.mkdir(parents=True, exist_ok=True)
        patch = dest / "uncommitted.patch"
        _git(tree, "diff", "--binary", "--no-color", f"--output={patch}", "HEAD")
        parts.append("uncommitted.patch")
    for name in names:
        if name.rstrip("/") in skip:
            continue
        try:
            _copy(tree / name, dest / "files" / name.rstrip("/"))
        except OSError as exc:
            raise SalvageError(f"could not copy {tree / name}: {exc}") from exc
    if names:
        parts.append("files/")
    return parts


def _bundle(tree: Path, dest: Path, spec: list[str]) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    _git(tree, "bundle", "create", str(dest / "commits.bundle"), *spec)
    if not (dest / "commits.bundle").is_file():
        raise SalvageError(f"git wrote no bundle for {tree}")


def _save_submodule(tree: Path, sub: str, dest: Path) -> list[str]:
    at = tree / sub
    work = W.tree_work(at)
    if not work.readable:
        raise SalvageError(f"submodule {sub} could not be measured: {work.msg}")
    names = [e.path for e in work.entries if not W.is_cache(e.path)]
    tracked = any(not e.untracked and not e.ignored for e in work.entries)
    parts = _save_work(at, dest, names, tracked, set())
    # every commit this copy alone holds: on any branch, tag or the stash, not only on HEAD
    local = ["HEAD", "--all", "--not", "--remotes"]
    ahead = W.git(at, "rev-list", "--count", *local)
    if not ahead.ok or not ahead.out.strip().isdigit():
        raise SalvageError(
            f"submodule {sub}: its commits could not be counted: {(ahead.err or ahead.out).strip()}"
        )
    if int(ahead.out.strip()) > 0:
        _bundle(at, dest, local)
        parts.append("commits.bundle")
    return [f"submodules/{sub}/{p}" for p in parts]


def _restore_notes(loss: Loss, saved: Saved) -> list[str]:
    notes = []
    if "uncommitted.patch" in saved.parts:
        notes.append(f"git checkout {loss.head or '<head>'} && git apply uncommitted.patch")
    if "files/" in saved.parts:
        notes.append("files/ holds each changed or untracked file as it was: copy them back")
    if saved.ref:
        notes.append(
            f"the commits stay reachable at {saved.ref}; commits.bundle is the same, as a file"
        )
    if "tree/" in saved.parts:
        notes.append("tree/ is the whole directory beyond caches, as it was")
    return notes


def save(root: Path, loss: Loss, *, now: str = "") -> Saved:
    """Write everything ``loss`` names that exists nowhere else; see the module text."""
    tree = Path(loss.path)
    if not (loss.holds_work or loss.submodules or loss.ignored):
        return Saved()
    stamp = now or CK.now_utc().strftime("%Y%m%dT%H%M%SZ")
    home = fsio.ensure_ignored_dir(root / SALVAGE_DIR, comment="work saved by `ddflow cleanup`")
    name = f"{safe_name(loss.name)}-{stamp}"
    dest = home / name
    serial = 1
    while dest.exists():
        serial += 1
        dest = home / f"{name}-{serial}"
    saved = Saved(dir=str(dest))
    try:
        dest.mkdir(parents=True)
        if not loss.readable:
            for src in work_files(tree):
                _copy(src, dest / "tree" / src.relative_to(tree))
            saved.parts.append("tree/")
        else:
            names = [*loss.uncommitted, *loss.untracked, *loss.ignored]
            saved.parts += _save_work(
                tree, dest, names, bool(loss.uncommitted), set(loss.submodules)
            )
            if loss.unmerged != 0 and loss.head:
                spec = [f"{loss.base}..HEAD"] if loss.unmerged > 0 else ["HEAD"]
                _bundle(tree, dest, spec)
                saved.parts.append("commits.bundle")
                saved.ref = REF_PREFIX + dest.name
                _git(root, "update-ref", saved.ref, loss.head)
            for sub in loss.submodules:
                saved.parts += _save_submodule(tree, sub, dest / "submodules" / sub)
        manifest = {
            **{k: v for k, v in loss.row().items() if k not in ("saved", "ref")},
            "base": loss.base,
            "saved_at": stamp,
            "parts": saved.parts,
            "ref": saved.ref,
            "restore": _restore_notes(loss, saved),
        }
        fsio.atomic_write(dest / "MANIFEST.json", json.dumps(manifest, indent=2) + "\n")
    except OSError as exc:
        raise SalvageError(f"could not save {tree} to {dest}: {exc}") from exc
    return saved
