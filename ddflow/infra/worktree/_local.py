"""Copying git-ignored, machine-local files from the primary into a worktree."""

from __future__ import annotations

import json
from pathlib import Path

from ...adapters.digest import hasher
from .. import fsio
from .. import worktree as _W

#: Where a tree remembers what ddflow copied into it, per name (its digest): kept in the
#: tree's own git dir, so it is never tracked, never shared between trees, and goes with
#: the tree when it is removed.
RECORD = "ddflow-local-files.json"


def tracks_local_file(primary: Path | str, name: str) -> bool:
    """Is ``name`` tracked in ``primary``? The check ``copy_local_files_report`` skips on,
    exposed so a caller reporting WHAT was skipped does not re-implement it and drift."""
    return _W.git(Path(primary), "ls-files", "--error-unmatch", "--", name).ok


#: Why `copy_local_files_report` did not copy a file. The caller reporting the outcome
#: maps these to its own wording; re-deriving them from the filesystem drifted once
#: already (dedupe on 07bf509c).
SKIP_ABSENT = "absent"
SKIP_PRESENT = "present"
SKIP_OUTSIDE = "outside"
SKIP_TRACKED = "tracked"
SKIP_FAILED = "failed"
#: A copy ddflow made that someone edited since, while the primary's file changed too: it
#: is never overwritten, and the reason says it now differs from the primary (Bd0832afb04).
SKIP_EDITED = "edited"
#: A file in the tree ddflow has no record of copying (made by hand, or copied before
#: copies were recorded) that differs from the primary's: kept, and named as differing.
SKIP_DIFFERS = "differs"


def _record_file(tree: Path) -> Path | None:
    r = _W.git(tree, "rev-parse", "--path-format=absolute", "--git-path", RECORD)
    return Path(r.out) if r.ok and r.out else None


def _load_record(at: Path | None) -> dict[str, str]:
    data = fsio.read_json(at) if at is not None else {}
    return {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}


def _save_record(at: Path | None, record: dict[str, str]) -> None:
    if at is None:
        return
    try:
        fsio.replace_text(at, json.dumps(record, sort_keys=True, indent=1) + "\n", fsync=False)
    except OSError:
        pass  # the record only enables a later refresh; losing it never loses a file


def _digest(path: Path) -> str:
    try:
        return hasher(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _present(src: Path, dst: Path, name: str, record: dict[str, str]) -> str | None:
    """What to do with ``name`` already in the tree: ``None`` (refresh it now), or the reason
    it stays. A copy ddflow made and nobody edited follows the primary; an edited one is
    never overwritten; a file ddflow did not record is kept and named when it differs."""
    if dst.is_symlink() or not dst.is_file():
        return SKIP_PRESENT
    now, want = _digest(dst), _digest(src)
    if not now or not want:
        return SKIP_PRESENT
    if now == want:
        return SKIP_PRESENT  # identical; never ADOPTED: equal bytes do not make it ddflow's
    copied = record.get(name, "")
    if not copied:
        return SKIP_DIFFERS
    return None if now == copied else SKIP_EDITED


def copy_local_files_report(primary: Path, tree: Path, names: list[str]) -> dict[str, str | None]:
    """Copy ``names`` -- git-ignored, machine-local files -- from the primary checkout
    into ``tree``, reporting WHY each was or was not copied.

    A worktree is a git checkout, so an UNTRACKED file (a tool's local config, such as a
    .roborev.toml that must not be committed) is simply absent from it, and the tool
    falls back to whatever its global default is. ``name -> None`` means copied; anything
    else is one of the ``SKIP_*`` reasons, so a caller that has to explain the outcome
    does not have to re-derive it (and cannot disagree with what actually happened):

    * ``SKIP_ABSENT``   -- missing from the primary (nothing to copy).
    * ``SKIP_PRESENT``  -- already in the tree and identical to the primary's.
    * ``SKIP_DIFFERS``  -- in the tree, differs from the primary's, and ddflow has no record
      of copying it (made by hand, or copied before copies were recorded): kept.
    * ``SKIP_EDITED``   -- a copy ddflow made that someone edited while the primary's file
      changed: never overwritten, and now known to differ (Bd0832afb04).
    * ``None`` also for a REFRESH: a copy ddflow made and nobody edited follows a change to
      the primary's file (the operator fixing a tool config reaches every live tree). A DANGLING symlink counts as present -- ``exists()`` alone reported it
      absent, and copy2 then wrote through it to a target outside the tree (bug
      B6fb68b641e).
    * ``SKIP_OUTSIDE``  -- resolves outside the repository.
    * ``SKIP_TRACKED``  -- git tracks it: the checkout already brought it.
    * ``SKIP_FAILED``   -- the copy itself failed (an unreadable source, a full disk). A
      convenience file must not kill the claim that called this after its worktree
      exists, and the half-written copy is removed, since the next claim would otherwise
      keep it as "already in the tree".
    """
    out: dict[str, str | None] = {}
    root = Path(primary).resolve()
    at = _record_file(Path(tree)) if names else None
    record = _load_record(at)
    for name in names:
        src = (root / name).resolve()
        dst = Path(tree) / name
        if not src.is_relative_to(root):
            out[name] = SKIP_OUTSIDE
            continue
        if not src.is_file():
            out[name] = SKIP_ABSENT
            continue
        if dst.exists() or dst.is_symlink():
            why = _present(src, dst, name, record)
            if why is not None:
                out[name] = why
                continue
        if tracks_local_file(root, name):
            out[name] = SKIP_TRACKED
            continue
        refreshing = dst.exists()
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if refreshing:  # a unique temp file renamed over it: a failed refresh keeps the
                # old copy, and no fixed staging name exists for a planted link to redirect
                mode = src.stat().st_mode & 0o777
                fsio.atomic_write(dst, src.read_bytes(), mode=mode, fsync=False)
            else:
                mode = src.stat().st_mode & 0o777
                fsio.atomic_write(dst, src.read_bytes(), mode=mode, fsync=False)
        except OSError:
            if not refreshing:  # a half-written NEW copy would read as present next time
                dst.unlink(missing_ok=True)
            out[name] = SKIP_FAILED
            continue
        record[name] = _digest(dst)
        out[name] = None
    _save_record(at, record)
    return out


def copy_local_files(primary: Path, tree: Path, names: list[str]) -> list[str]:
    """The names actually copied, per `copy_local_files_report`."""
    return [n for n, why in copy_local_files_report(primary, tree, names).items() if why is None]
