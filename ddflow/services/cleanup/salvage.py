"""Where `cleanup --force` puts a worktree: moved whole, never deleted (CLN-force-any-worktree).

OPERATOR Q8640ad2bcd: "move the whole worktree into .ddflow/local/salvage/ with one rename, so
nothing is deleted without being saved". `move` makes one folder under the git-ignored salvage
directory (`[worktree].salvage_dir`):

* ``tree/``: the worktree itself, renamed there. Nothing in it is listed, read or judged first,
  so there is nothing a listing could miss: files git ignores, a repository in an untracked
  folder, a link, a folder nobody may open all come along;
* ``gitdir/``: git's own directory for the worktree, renamed there too. It holds the index, an
  unfinished merge or rebase, the lock, and the repositories of the tree's submodules;
* ``refs/ddflow/salvage/<folder>``: a ref on the commit the tree stood on, so it stays
  reachable in the repository whatever happens to its branch;
* ``MANIFEST.json``: what the tree was, where it came from and how to look at it again.

A rename is all or nothing and needs one filesystem. A tree that cannot be renamed there stays
exactly where it was and `SalvageError` says why; nothing is copied instead, since a copy is a
listing again. `entries` and `prune` are the retention rule: a folder older than
`[worktree].salvage_keep_days` is removed by `cleanup --apply`, with its ref.
"""

from __future__ import annotations

import errno
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...core import clock as CK
from ...core.flow import safe_name
from ...infra import fsio
from ...infra import worktree as W

REF_PREFIX = "refs/ddflow/salvage/"
MANIFEST = "MANIFEST.json"
_SHA = re.compile(r"[0-9a-f]{40,64}")
_DAY_S = CK.AGE_UNITS["days"][0]


class SalvageError(RuntimeError):
    """The tree could not be moved: it is where it was, and nothing may be recorded."""


@dataclass
class Saved:
    """Where the tree went: ``dir`` is the salvage folder, ``ref`` the ref on its commit."""

    dir: str = ""
    ref: str = ""
    parts: list[str] = field(default_factory=list)


def home(root: Path, salvage_dir: str) -> Path:
    """The salvage directory: `[worktree].salvage_dir`, relative to the repository root."""
    return root / salvage_dir


def _head(root: Path, admin: Path | None) -> str:
    """The commit the tree stands on, read from git's own directory for it and never from the
    tree ("" when git keeps no directory for it, or its branch has no commit yet)."""
    if admin is None:
        return ""
    try:
        text = (admin / "HEAD").read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SalvageError(f"{admin}/HEAD could not be read: {exc}") from exc
    if _SHA.fullmatch(text):
        return text
    name = text.removeprefix("ref:").strip()
    found = W.git(root, "rev-parse", "--verify", "-q", f"{name}^{{commit}}")
    return found.out.strip() if found.ok else ""


def _why(exc: OSError, what: Path, dest: Path) -> str:
    if exc.errno == errno.EXDEV:
        return (
            f"{what} is on another filesystem than the salvage folder {dest.parent}, and a "
            f"tree is moved with one rename, never copied: set `worktree.salvage_dir` to a "
            f"directory on the same filesystem as the worktrees and the repository "
            f"(`ddflow config --set worktree.salvage_dir <dir>`)"
        )
    return f"{what} could not be moved to {dest}: {exc}"


def _relink(dest: Path, common: str) -> bool:
    """Point the moved tree and git's moved directory at each other, so `git status` in
    ``tree/`` answers again. A convenience: the files are saved whether or not it works."""
    tree, gitdir = dest / "tree", dest / "gitdir"
    try:
        fsio.atomic_write(gitdir / "gitdir", f"{tree / '.git'}\n")
        if common:
            fsio.atomic_write(gitdir / "commondir", f"{common}\n")
        link = tree / ".git"
        if link.is_symlink() or link.is_dir():
            return False  # not a worktree's link file: left as it is
        fsio.atomic_write(link, f"gitdir: {gitdir}\n")
    except OSError:
        return False
    return True


def _manifest(dest: Path, facts: dict[str, Any], **more: Any) -> None:
    body = {
        **facts,
        **more,
        "restore": [
            "tree/ is the worktree as it was, moved here whole: nothing was left out",
            "gitdir/ is git's directory for it: its index, an unfinished merge or rebase, and "
            "the repositories of its submodules under gitdir/modules/",
            "`git status` and `git diff` inside tree/ answer when `relinked` is true",
            "the commit it stood on stays reachable in the repository at `ref`",
        ],
    }
    fsio.atomic_write(dest / MANIFEST, json.dumps(body, indent=2) + "\n")


def move(
    root: Path,
    tree: Path,
    *,
    home: Path,
    admin: str = "",
    facts: dict[str, Any] | None = None,
    now: str = "",
) -> Saved:
    """Rename ``tree``, and git's directory ``admin`` for it, into a new folder under ``home``.
    Raises `SalvageError` with the tree where it was; returns only once it is gone from there."""
    tree, admin_dir = Path(tree), Path(admin) if admin else None
    head = _head(root, admin_dir)  # before anything is made: an unreadable HEAD stops here
    stamp = now or CK.now_iso(timespec="seconds")
    name = f"{safe_name(tree.name)}-{CK.compact_at()[:15]}Z"
    try:
        fsio.ensure_ignored_dir(home, comment="worktrees moved here by `ddflow cleanup --force`")
        dest, serial = home / name, 1
        while dest.exists():
            serial += 1
            dest = home / f"{name}-{serial}"
        dest.mkdir(parents=True)
    except OSError as exc:
        raise SalvageError(f"the salvage folder under {home} could not be made: {exc}") from exc
    saved = Saved(dir=str(dest))
    if head:
        saved.ref = REF_PREFIX + dest.name
        kept = W.git(root, "update-ref", saved.ref, head)
        if not kept.ok:
            _undo(root, dest, saved.ref)
            raise SalvageError(
                f"no ref could be put on {head[:12]}: {(kept.err or kept.out).strip()}"
            )
    common = W.git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    try:
        _manifest(dest, facts or {}, saved_at=stamp, ref=saved.ref, head=head, relinked=False)
        if admin_dir is not None:
            _rename(admin_dir, dest / "gitdir")
            saved.parts.append("gitdir/")
        try:
            _rename(tree, dest / "tree")
        except SalvageError:
            if admin_dir is not None:  # put git's directory back: the tree is as it was
                (dest / "gitdir").rename(admin_dir)
            raise
    except (OSError, SalvageError) as exc:
        left = "" if _undo(root, dest, saved.ref) else f" (what was made stays in {dest})"
        raise SalvageError(f"{exc}{left}") from exc
    saved.parts.append("tree/")
    relinked = admin_dir is not None and _relink(dest, common.out.strip() if common.ok else "")
    try:
        _manifest(dest, facts or {}, saved_at=stamp, ref=saved.ref, head=head, relinked=relinked)
    except OSError:
        pass  # the first manifest stands; the tree is moved and that is what counts
    return saved


def _rename(what: Path, dest: Path) -> None:
    try:
        what.rename(dest)
    except OSError as exc:
        raise SalvageError(_why(exc, what, dest)) from exc
    if what.exists() or not (dest.exists() or dest.is_symlink()):
        raise SalvageError(f"{what} was not moved to {dest}")


def _undo(root: Path, dest: Path, ref: str) -> bool:
    """Take back a folder that received nothing: only its manifest may be in it."""
    if ref:
        W.git(root, "update-ref", "-d", ref)
    try:
        (dest / MANIFEST).unlink(missing_ok=True)
        dest.rmdir()
    except OSError:
        return False
    return True


@dataclass(frozen=True)
class Entry:
    """One salvage folder, as the retention rule sees it."""

    name: str
    path: str
    item: str
    #: Whole days since it was saved; None when its manifest does not say (never "old").
    age_days: int | None
    keep_days: int
    #: Older than the rule allows: `cleanup --apply` removes it.
    due: bool

    def row(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "item": self.item,
            "age_days": self.age_days,
            "keep_days": self.keep_days,
            "due": self.due,
        }

    def render(self) -> str:
        age = "of unknown age" if self.age_days is None else f"{self.age_days} day(s) old"
        if self.due:
            rule = f"older than {self.keep_days} day(s): --apply removes it"
        elif self.keep_days and self.age_days is not None:
            rule = f"kept until it is {self.keep_days} day(s) old"
        else:
            rule = "kept"
        return f"salvage  {self.name}  {age}; {rule}  ({self.path})"


def _saved_at(folder: Path) -> tuple[str, float | None]:
    """(item, when it was saved as a timestamp): from the folder's manifest only. A folder
    whose manifest cannot be read has no age, so no rule ever removes it."""
    try:
        body = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
        at = CK.parse_ts(str(body["saved_at"])).timestamp()
    except (OSError, ValueError, KeyError, TypeError):
        return "", None
    return str(body.get("item") or ""), at


def entries(home: Path, keep_days: int, *, now: float | None = None) -> list[Entry]:
    """Every folder `move` made under ``home``, oldest name first. ``keep_days`` 0 keeps all."""
    now = CK.now_utc().timestamp() if now is None else now
    out = []
    for folder in sorted(home.iterdir()) if home.is_dir() else ():
        if not folder.is_dir() or not (folder / MANIFEST).exists():
            continue  # not one of ours (recovery keeps its patch files here too)
        item, at = _saved_at(folder)
        age = None if at is None else max(0, int((now - at) // _DAY_S))
        due = bool(keep_days and age is not None and age > keep_days)
        out.append(Entry(folder.name, str(folder), item, age, keep_days, due))
    return out


def prune(
    root: Path, home: Path, keep_days: int, *, now: float | None = None
) -> tuple[list[str], list[str]]:
    """Remove every salvage folder the rule calls due, and its ref. (lines, failures): one
    line per folder; a folder or a ref that could not be removed is in both."""
    done: list[str] = []
    failed: list[str] = []
    for e in entries(home, keep_days, now=now):
        if not e.due:
            continue
        try:
            fsio.rmtree(e.path, ignore_errors=False)
        except OSError as exc:
            failed.append(f"kept salvage {e.name}: it could not be removed: {exc}")
            done.append(failed[-1])
            continue
        ref = REF_PREFIX + e.name
        dropped = W.git(root, "update-ref", "-d", ref)
        if not dropped.ok:
            failed.append(
                f"removed salvage {e.name}, but its ref {ref} stays: "
                f"{(dropped.err or dropped.out).strip()}"
            )
            done.append(failed[-1])
            continue
        done.append(f"removed salvage {e.name} ({e.age_days} day(s) old, kept {keep_days})")
    return done, failed
