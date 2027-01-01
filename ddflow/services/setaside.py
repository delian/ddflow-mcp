"""Set a worktree's uncommitted work aside while a base is merged in, and put it back
(`ddflow sync --keep-local`), without `git stash`: its stack is shared by every worktree, and the
project forbids agents to touch it (B-sync-keep-local-uses-git-stash).

`away` MOVES the changed files into a folder of the salvage directory (`[worktree].salvage_dir`),
so each is in one place at any moment, after it wrote the manifest that says what was where:

* ``files/<path>``: the file as it was in the tree;
* ``staged/<path>``: what was staged of it;
* ``MANIFEST.json`` and ``refs/ddflow/salvage/<folder>``: as `cleanup.salvage` writes them, so
  after a crash `ddflow cleanup` lists the folder with its age.

An untracked file, ignored or not, stays where it is unless the base, or a file put back in its
place, needs the path. `back` returns each file: moved back where the base left it alone, merged where it did not; the
folder keeps the one it was merged from. One that does not merge stays there, and the base's version
in the tree: nothing is overwritten.

Ports and adapters: git and the filesystem through their adapters; no process, no clock of its own.
"""

from __future__ import annotations

import errno
import json
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from ..adapters import git as G
from ..core import clock as CK
from ..core.flow import safe_name
from ..infra import fsio
from .cleanup.salvage import MANIFEST, REF_PREFIX
from .pins_text import _merge_file, merge_pin_text

#: How many names are tried for the folder of one second.
_NAMES = 100
#: What the `merge` attribute may say of a file that is merged here; git merges any other one with a
#: driver of its own, or not at all.
_TEXT = ("unspecified", "set", "text", "union", "pinsregen")
LINK, EXECUTABLE, PLAIN, SUBMODULE = "120000", "100755", "100644", "160000"


class Blob(NamedTuple):
    """One version of a file as git keeps it."""

    mode: str
    sha: str


class SetAsideError(RuntimeError):
    """The work could not be set aside. The message says where it is."""


class _Conflict(Exception):
    """Two versions of a file that do not merge."""


@dataclass
class File:
    path: str
    #: in the commit the tree stood on, staged, and in the tree; None where it was absent.
    head: Blob | None
    staged: Blob | None
    here: Blob | None
    #: only announced (`git add -N`): git knows the path, nothing of it is staged
    announced: bool = False

    def row(self) -> dict:
        return {"path": self.path, "head": self.head, "staged": self.staged, "tree": self.here}


@dataclass
class Aside:
    folder: Path
    files: list[File] = field(default_factory=list)
    #: the files `back` left in the folder
    kept: list[str] = field(default_factory=list)
    #: those it merged with the base's change; the folder has them as they were
    merged: list[str] = field(default_factory=list)
    #: those of ``kept`` that are back in the tree, only not in the index as they were
    unstaged: list[str] = field(default_factory=list)
    #: what could not be tidied up afterwards, and the next step; the work itself is back
    left: str = ""


def _name(raw: bytes) -> str:
    """A path as `G.paths` spells it, whatever its bytes are; `_raw` is the way back."""
    return raw.decode("utf-8", "surrogateescape")


def _raw(name: str) -> bytes:
    return name.encode("utf-8", "surrogateescape")


def _is_there(at: Path) -> bool:
    """Whether anything is at ``at``, a link to nowhere included."""
    return at.is_symlink() or at.exists()


def _is_folder(at: Path) -> bool:
    return at.is_dir() and not at.is_symlink()


def _above(path: str) -> list[str]:
    """The folders ``path`` is in, below the top."""
    return [str(p) for p in Path(path).parents if p != Path()]


def _behind_link(top: Path, path: str) -> bool:
    """Whether a folder between ``top`` and ``path`` is a link: what is there is not in ``top``."""
    return any((top / p).is_symlink() for p in _above(path))


def _holds(top: Path, path: str) -> bool:
    """Whether ``top``, the tree or a part of the folder, has a file or a link of its own there."""
    at = top / path
    return _is_there(at) and not _is_folder(at) and not _behind_link(top, path)


def _git(tree: Path, *args: str, **kw) -> G.GitResult:
    return G.run(tree, *args, check=True, **kw)


def _names(tree: Path, *args: str) -> set[str]:
    found = G.paths(tree, *args)
    if found is None:
        raise G.GitError(f"git {' '.join(args)} failed")
    return set(found)


def _diff(tree: Path, *args: str) -> set[str]:
    return _names(tree, "diff", "--name-only", "--no-renames", "--ignore-submodules=all", *args)


def _commit(tree: Path, rev: str) -> dict[str, Blob]:
    return {p: Blob(mode, sha) for mode, sha, p, _ in G.tree_entries(tree, rev)}


def _index(tree: Path) -> dict[str, Blob]:
    raw = _git(tree, "ls-files", "--stage", z=True).out_bytes or b""
    out = {}
    for rec in filter(None, raw.split(b"\0")):
        meta, _, path = rec.partition(b"\t")
        mode, sha, _stage = meta.decode().split()
        out[_name(path)] = Blob(mode, sha)
    return out


def _on_disk(at: Path, tree: Path, path: str) -> Blob | None:
    """The file ``at`` as git would store it under ``path`` (its line ends and filters applied)."""
    if at.is_symlink():
        data, mode, how = bytes(at.readlink()), LINK, "--no-filters"
    elif at.is_file():
        data, mode = at.read_bytes(), EXECUTABLE if at.stat().st_mode & 0o100 else PLAIN
        how = f"--path={path}"
    else:
        return None
    return Blob(mode, _git(tree, "hash-object", "-w", how, "--stdin", input=data).out)


def _flagged(tree: Path) -> set[str]:
    """The tracked files git was told not to look at: a lower-case tag, or `S`."""
    raw = _git(tree, "ls-files", "-v", z=True).out_bytes or b""
    tagged = [_name(x) for x in raw.split(b"\0") if x]
    return {x[2:] for x in tagged if x[0].islower() or x[0] == "S"}


def _below(tree: Path, path: str) -> set[str]:
    """Every file and link under the folder ``path`` of ``tree``; none when it is no folder."""
    if not _is_folder(tree / path) or _behind_link(tree, path):
        return set()
    if _is_there(tree / path / ".git"):
        raise SetAsideError(f"a repository of its own is in the way of the merge: {path}")
    found: set[str] = set()
    for at in (tree / path).iterdir():
        name = f"{path}/{at.name}"
        found |= _below(tree, name) if _is_folder(at) else {name}
    return found


def _in_the_way(tree: Path, wanted: set[str]) -> set[str]:
    """The files that stand where one of ``wanted`` goes: at it, above it or below it. Looked for
    in the tree and not in git's listing, which leaves out the ignored ones that it merges over."""
    places = {q for p in wanted for q in (p, *_above(p))}
    return {p for p in places if _holds(tree, p)}.union(*(_below(tree, p) for p in wanted))


def lost_to(tree: Path, base: str) -> list[str]:
    """The files of ``tree`` that bringing ``base`` in would remove without a word: git merges over
    one it ignores. One that says what ``base`` has there loses nothing. Raises `SetAsideError` when
    that cannot be told."""
    try:
        staged, there = _index(tree), _commit(tree, base)
        found = _in_the_way(tree, _diff(tree, "HEAD", base)) - set(staged)
        return sorted(p for p in found if _on_disk(tree / p, tree, p) != there.get(p))
    except (G.GitError, OSError) as exc:
        raise SetAsideError(str(exc)) from exc


def _found(tree: Path, base: str) -> list[File]:
    """The files to set aside before ``base`` is merged in."""
    head, staged = _commit(tree, "HEAD"), _index(tree)
    seen = _diff(tree, "--cached", "--ita-invisible-in-index", "HEAD")
    announced = _diff(tree, "--cached", "--ita-visible-in-index", "HEAD") - seen
    changed = _diff(tree, "HEAD") | _diff(tree, "--cached", "HEAD")
    coming = _diff(tree, "HEAD", base)
    changed |= _in_the_way(tree, changed & set(head) | coming) - set(staged)
    flagged = _flagged(tree)
    unseen = {p for p in coming & flagged if _holds(tree, p)}
    unseen = {p for p in unseen if _on_disk(tree / p, tree, p) != head.get(p)}
    if marked := sorted(changed & flagged | unseen):
        raise SetAsideError(
            f"{marked[0]} is marked assume-unchanged or skip-worktree, so git does not see what "
            "changed in it: take the mark away (`git update-index --no-assume-unchanged "
            "--no-skip-worktree PATH`) and run this again"
        )
    return [
        File(
            p,
            head.get(p),
            None if p in announced else staged.get(p),
            _on_disk(tree / p, tree, p) if _holds(tree, p) else None,
            p in announced,
        )
        for p in sorted(changed)
    ]


def _new_folder(home: Path, tree: Path) -> Path:
    fsio.ensure_ignored_dir(home, comment="work set aside or moved here by ddflow")
    name = f"sync-{safe_name(tree.name)}-{CK.compact_at()[:15]}Z"
    for serial in range(1, _NAMES + 1):
        folder = home / (name if serial == 1 else f"{name}-{serial}")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue
    raise OSError(f"{home} holds {_NAMES} folders named {name} already")


def _move(src: Path, dst: Path) -> None:
    """Move ``src`` to ``dst``, where nothing is; whole, or not at all."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        fsio.replace_path(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        _carry(src, dst)


def _carry(src: Path, dst: Path) -> None:
    """`_move` to another filesystem. ``src`` is renamed in its own folder first, so what is written
    to its path from then on is a file of its own, which nothing here removes."""
    names = (src.with_name(f".ddflow-moving-{n}") for n in range(_NAMES))
    held = next((at for at in names if not _is_there(at)), None)
    if held is None:
        raise OSError(f"{src.parent} holds {_NAMES} files named .ddflow-moving-N already")
    fsio.replace_path(src, held)
    try:
        was = held.lstat()
        _copy(held, dst)
        now = held.lstat()  # a program that has the file open writes to it whatever its name is
        if (was.st_size, was.st_mtime_ns) != (now.st_size, now.st_mtime_ns):
            fsio.unlink(dst)
            raise OSError(f"{src} was written to while it was copied: run this again")
        try:
            fsio.unlink(held)
        except OSError:
            fsio.unlink(dst)
            raise
    except OSError as exc:
        try:
            _place(held, src)
        except OSError:
            raise OSError(f"{exc}; {src} as it was is in {held}") from exc
        raise


def _drop_empty(folder: Path, top: Path) -> None:
    """Remove ``folder`` and the folders above it, below ``top``, that hold nothing any more. What
    cannot be removed stays: this only tidies up."""
    with suppress(OSError):
        while folder != top and folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
            folder = folder.parent


def _clear(tree: Path, path: str) -> None:
    """Remove ``path`` of ``tree`` when it is a folder that holds no file, only folders like it."""
    at = tree / path
    if _is_folder(at) and not _behind_link(tree, path):
        for inner in list(at.iterdir()):
            _clear(tree, f"{path}/{inner.name}")
        _drop_empty(at, at.parent)


def away(tree: Path, base: str, home: Path) -> Aside | None:
    """Move the uncommitted work of ``tree`` into a new folder under ``home`` and leave the tree as
    its commit has it; None when there is none. Raises `SetAsideError`, with the work put back."""
    try:
        files = _found(tree, base)
    except (G.GitError, OSError) as exc:
        raise SetAsideError(str(exc)) from exc
    if not files:
        return None
    aside = Aside(Path(), files)
    try:
        aside.folder = _new_folder(home, tree)
        _describe(aside, tree)
        for f in files:
            if f.here is not None:
                _move(tree / f.path, aside.folder / "files" / f.path)
                _drop_empty((tree / f.path).parent, tree)
        for f in files:
            _clear(tree, f.path)
        _checkout(tree, [f for f in files if f.head or f.staged or f.announced])
    except (G.GitError, OSError) as exc:
        if aside.folder.name:
            _undo(aside, tree)
        gone = [p for p in aside.kept if p not in aside.unstaged]
        where = f"; {', '.join(gone)} could not be put back, see {aside.folder}" if gone else ""
        if aside.unstaged:
            where += (
                f"; {', '.join(aside.unstaged)}: the file is back, but not in the index: `git add` "
                f"or `git add -N` it again ({aside.folder}/staged/ has what was staged)"
            )
        where += f"; {aside.left}" if aside.left else ""
        raise SetAsideError(f"{exc}{where}") from exc
    return aside


def _undo(aside: Aside, tree: Path) -> list[str]:
    """Take back an `away` that failed on its way: the files that could not be, which stay."""
    # as in `back`: what goes away first makes room for what comes
    for f in sorted(aside.files, key=lambda f: f.here is not None):
        files, there = aside.folder / "files", _holds(tree, f.path)
        try:
            if _holds(files, f.path):
                _put(aside.folder, tree, f.path, files / f.path, f.head if there else None)
            elif f.here is None and there:
                _put(aside.folder, tree, f.path, None, f.head)
        except (_Conflict, G.GitError, OSError):
            aside.kept.append(f.path)
    _restage(aside, tree, {f.path: f.staged for f in aside.files})
    return _close(aside, tree)


def _restage(aside: Aside, tree: Path, blobs: dict[str, Blob | None]) -> None:
    """Stage ``blobs`` and announce again what was only announced. A file for which git cannot
    counts as kept: its content is back, what was staged of it is not."""
    lost = set()
    try:
        _stage(tree, blobs)
    except (G.GitError, OSError):
        lost = {f.path for f in aside.files if f.path in blobs and f.staged != f.head}
    for f in aside.files:
        if f.announced and f.path not in aside.kept and _holds(tree, f.path):
            try:
                _git(tree, "--literal-pathspecs", "add", "--force", "-N", "--", f.path)
            except (G.GitError, OSError):
                lost.add(f.path)
    aside.unstaged = sorted(lost.difference(aside.kept))
    aside.kept = sorted(lost.union(aside.kept))


def _close(aside: Aside, tree: Path) -> list[str]:
    """Remove the folder and its ref when nothing in it is needed; the files that did not go back."""
    if aside.kept or aside.merged:
        return aside.kept
    ref = REF_PREFIX + aside.folder.name
    manifest, said = aside.folder / MANIFEST, ""
    try:
        said = manifest.read_text(encoding="utf-8")
        fsio.rmtree(aside.folder, ignore_errors=False)
    except OSError as exc:
        # `cleanup` knows a folder by its manifest and its ref: both stay with what is left of it
        if said and aside.folder.is_dir() and not manifest.exists():
            with suppress(OSError):
                fsio.atomic_write(manifest, said)
        aside.left = (
            f"the folder {aside.folder} is not needed any more but could not be removed ({exc}): "
            "remove it, or let `ddflow cleanup --apply` do it when it is old enough"
        )
        return []
    if not G.delete_ref(tree, ref):
        aside.left = f"the ref {ref} could not be deleted: `git update-ref -d {ref}` does it"
    return []


def _describe(aside: Aside, tree: Path) -> None:
    head = _git(tree, "rev-parse", "HEAD").out
    ref = REF_PREFIX + aside.folder.name
    G.set_ref(tree, ref, head)
    body = {
        "item": tree.name,
        "tree": str(tree),
        "saved_at": CK.now_iso(timespec="seconds"),
        "head": head,
        "ref": ref,
        "files": [f.row() for f in aside.files],
        "restore": [
            "uncommitted work that `ddflow sync --keep-local` set aside and did not put back",
            "files/ holds each file as it was in the tree, staged/ what was staged of it",
            "met/ is what stood in a file's place when it was to go back, if that is not in the tree",
            "a file whose `tree` is null had been deleted; `head` is the commit it was changed from",
        ],
    }
    fsio.atomic_write(aside.folder / MANIFEST, json.dumps(body, indent=2) + "\n")
    staged = {f.path: f.staged for f in aside.files if f.staged and f.staged != f.head}
    blobs = G.read_blobs(tree, sorted({b.sha for b in staged.values() if b.mode != SUBMODULE}))
    for path, blob in staged.items():
        if blob.sha in blobs:
            _write(aside.folder / "staged" / path, blobs[blob.sha], blob.mode)


def _write(at: Path, data: bytes, mode: str) -> None:
    at.parent.mkdir(parents=True, exist_ok=True)
    if mode == LINK:
        at.unlink(missing_ok=True)
        at.symlink_to(_name(data))
        return
    at.write_bytes(data)
    at.chmod(at.stat().st_mode | 0o111 if mode == EXECUTABLE else at.stat().st_mode & ~0o111)


def _stage(tree: Path, blobs: dict[str, Blob | None]) -> None:
    if blobs:
        none = f"0 {'0' * len(_git(tree, 'rev-parse', 'HEAD').out)}"
        lines = (
            _raw(f"{b.mode} {b.sha}\t{p}\0" if b else f"{none}\t{p}\0") for p, b in blobs.items()
        )
        _git(tree, "update-index", "-z", "--index-info", input=b"".join(lines))


def _checkout(tree: Path, files: list[File]) -> None:
    """Index and tree as the commit has these ``files``, which are gone from the tree."""
    _stage(tree, {f.path: f.head for f in files})
    names = b"".join(_raw(f"{f.path}\0") for f in files if f.head)
    if names:
        _git(tree, "checkout-index", "--index", "-z", "--stdin", input=names)


def _merged(tree: Path, path: str, base: Blob | None, mine: Blob | None, new: Blob | None):
    """What becomes of a file that was ``base``, is ``mine`` here and ``new`` after the merge."""
    if mine in (base, new):
        return new
    if new == base:
        return mine
    if not (base and mine and new) or {base.mode, mine.mode, new.mode} - {PLAIN, EXECUTABLE}:
        raise _Conflict
    driver = _git(tree, "check-attr", "merge", "--", path).out.rsplit(": ", 1)[-1]
    if driver not in _TEXT:
        raise _Conflict
    blobs = G.read_blobs(tree, sorted({base.sha, mine.sha, new.sha}))
    three = (blobs[mine.sha], blobs[base.sha], blobs[new.sha])
    if driver == "pinsregen":
        data, conflicted = merge_pin_text(*three)
    else:
        code, data = _merge_file(three, *(["--union"] if driver == "union" else []))
        conflicted = code != 0
    if conflicted:
        raise _Conflict
    sha = _git(tree, "hash-object", "-w", "--no-filters", "--stdin", input=data).out
    return Blob(mine.mode if mine.mode != base.mode else new.mode, sha)


def back(aside: Aside, tree: Path) -> list[str]:
    """Put the work back into ``tree``, whatever its commit is now. The files that did not go back,
    which stay in the folder; without any, or any merged one, the folder and its ref are gone."""
    try:
        now = _commit(tree, "HEAD")
    except (G.GitError, OSError):
        aside.kept = [f.path for f in aside.files]
        return aside.kept
    stage: dict[str, Blob | None] = {}
    # a folder can stand where a file was: what goes away first makes room for what comes
    for f in sorted(aside.files, key=lambda f: f.here is not None):
        try:
            staged = _back_one(aside, tree, f, now.get(f.path))
        except (_Conflict, G.GitError, OSError):
            aside.kept.append(f.path)
            aside.merged = [p for p in aside.merged if p != f.path]
            continue
        if staged != now.get(f.path):
            stage[f.path] = staged
    aside.kept.sort()
    _restage(aside, tree, stage)
    for f in aside.files:
        if f.path not in {*aside.kept, *aside.merged}:  # what is left is what is not in the tree
            for part in ("files", "staged"):
                _discard(aside.folder / part, f.path)
    return _close(aside, tree)


def _back_one(aside: Aside, tree: Path, f: File, new: Blob | None) -> Blob | None:
    """Put one file back; what is to be staged of it. A `_Conflict` leaves the tree's file alone."""
    folder = aside.folder
    saved = folder / "files" / f.path
    has = _holds(folder / "files", f.path)
    mine = (
        _on_disk(saved, tree, f.path) if has else None
    )  # not the listing's: it may have been written to since
    if f.here is not None and mine is None:
        raise _Conflict
    here = _merged(tree, f.path, f.head, mine, new)
    staged = _merged(tree, f.path, f.head, f.staged, new)
    merged = here not in (mine, new)
    if merged or staged not in (f.staged, new):
        aside.merged.append(f.path)
    if here == new:
        return staged
    if merged and here:
        text = _git(tree, "cat-file", "--filters", f"--path={f.path}", here.sha, binary=True)
        saved = folder / "merged" / f.path
        _write(saved, text.out_bytes or b"", here.mode)
    _put(folder, tree, f.path, saved if here else None, new)
    return staged


def _put(folder: Path, tree: Path, path: str, source: Path | None, expected: Blob | None) -> None:
    """Put ``source`` (None: nothing) in the place of the ``expected`` version of ``path``. Any
    other version there, whenever it was written, stays there and raises `_Conflict`: what is
    replaced is taken out of the tree and looked at first, and nothing is placed over a file."""
    at, met = tree / path, folder / "met" / path
    if _behind_link(tree, path):
        raise _Conflict
    _clear(tree, path)
    if _is_folder(at) or _is_folder(met) or _is_there(at) is not (expected is not None):
        raise _Conflict
    try:
        if expected is not None:
            _move(at, met)
            if _on_disk(met, tree, path) != expected:
                _place(met, at)
                raise _Conflict
        if source is not None:
            _place(source, at)
        # a program that had it open may have written to it since: then it stays in `met/`. What is
        # written between this look and the removal is lost, as when git itself replaces a file
        late = expected is not None and _on_disk(met, tree, path) != expected
    except (OSError, G.GitError) as exc:
        if _is_there(met) and not _is_there(at):
            _place(met, at)
        raise _Conflict from exc
    if late:
        raise _Conflict
    _discard(folder / "met", path)
    _drop_empty(at.parent, tree)


def _place(source: Path, at: Path) -> None:
    """Move ``source`` to ``at``; FileExistsError when anything is there by then."""
    at.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink():
        _copy(source, at)
    else:
        try:
            at.hardlink_to(source)
        except FileExistsError:
            raise
        except OSError:  # another filesystem, or one without hard links
            _copy(source, at)
    with suppress(
        OSError
    ):  # it is in its place: a copy that stays in the folder is told by `_close`
        fsio.unlink(source)


def _copy(source: Path, at: Path) -> None:
    """Copy a file or a link to ``at``, over nothing; what fails on the way leaves nothing there."""
    if source.is_symlink():
        at.symlink_to(source.readlink())
        return
    data = source.read_bytes()
    fh = at.open("xb")  # from here on the file at `at` is this one
    try:
        with fh:  # a filesystem may tell only at the close that the disk was full
            fh.write(data)
        at.chmod(source.stat().st_mode)
    except OSError:
        fsio.unlink(at)
        raise


def _discard(top: Path, path: str) -> None:
    """Remove a copy that is not needed any more. One that stays is told by `_close`, which cannot
    remove the folder then."""
    if _holds(top, path):
        with suppress(OSError):
            fsio.unlink(top / path)
        _drop_empty((top / path).parent, top)
