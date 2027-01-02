"""The files of a tree that stand where a merge writes.

git refuses to merge over an untracked file, but it merges over one it IGNORES and says nothing, so the
only copy of a local file could be gone after a sync or a landing. Every merge into a tree that somebody
works in asks `lost_to` first, which moves and removes nothing. `over_same` lands over files that already say what
the merge writes, and is the only part that moves any.

Ports and adapters: git through its adapter; files are renamed through `infra.fsio` and `pathlib`, and no
content is read into memory."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

from ...adapters import git as G
from ..fsio import rmtree, unused_dir
from ._mergecore import GIT_REFUSED, _overwritten

LINK, EXECUTABLE, PLAIN, SUBMODULE = "120000", "100755", "100644", "160000"
#: git's exit code for a command line it does not know.
USAGE = 129
#: How many files in the way a refusal names.
NAMED = 20


class Blob(NamedTuple):
    """One version of a file as git keeps it."""

    mode: str
    sha: str


def _name(raw: bytes) -> str:
    """A path as `G.paths` spells it, whatever its bytes are; `_raw` is the way back."""
    return raw.decode("utf-8", "surrogateescape")


def _raw(name: str) -> bytes:
    return name.encode("utf-8", "surrogateescape")


def _is_there(at: Path) -> bool:
    """Whether anything is at ``at``, a link to nowhere included."""
    return at.is_symlink() or at.exists()


def _is_folder(at: Path) -> bool:
    """A folder of its own; a link to one is an entry like a file and is never walked."""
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


def _on_disk(at: Path, tree: Path, path: str, *, store: bool = True) -> Blob | None:
    """The file ``at`` as git would store it under ``path`` (its line ends and filters applied).
    Without ``store`` git only says its name and keeps no copy: a local file may hold a secret."""
    keep = ("-w",) if store else ()
    if at.is_symlink():
        named = _git(
            tree, "hash-object", *keep, "--no-filters", "--stdin", input=bytes(at.readlink())
        )
        return Blob(LINK, named.out)
    if not at.is_file():
        return None
    mode = EXECUTABLE if at.stat().st_mode & 0o100 else PLAIN
    # git reads the file itself: a large one is not held here
    return Blob(
        mode, _git(tree, "hash-object", *keep, f"--path={path}", "--", str(at.absolute())).out
    )


def _stage(tree: Path, blobs: dict[str, Blob | None]) -> None:
    if blobs:
        none = f"0 {'0' * len(_git(tree, 'rev-parse', 'HEAD').out)}"
        lines = (
            _raw(f"{b.mode} {b.sha}\t{p}\0" if b else f"{none}\t{p}\0") for p, b in blobs.items()
        )
        _git(tree, "update-index", "-z", "--index-info", input=b"".join(lines))


def _checkout(tree: Path, heads: dict[str, Blob | None]) -> None:
    """Index and tree as the commit has these paths, which are gone from the tree."""
    _stage(tree, heads)
    names = b"".join(_raw(f"{path}\0") for path, head in heads.items() if head)
    if names:
        _git(tree, "checkout-index", "--index", "-z", "--stdin", input=names)


def _below(tree: Path, path: str) -> set[str]:
    """Every file and link under the folder ``path`` of ``tree``; none when it is no folder."""
    if not _is_folder(tree / path) or _behind_link(tree, path):
        return set()
    found: set[str] = set()
    folders = [path]
    while folders:
        folder = folders.pop()
        if _is_there(tree / folder / ".git"):
            raise G.GitError(f"a repository of its own is in the way of the merge: {folder}")
        for at in (tree / folder).iterdir():
            (folders.append if _is_folder(at) else found.add)(f"{folder}/{at.name}")
    return found


def _in_the_way(tree: Path, wanted: set[str]) -> set[str]:
    """The files that stand where one of ``wanted`` goes: at it, above it or below it. Looked for
    in the tree and not in git's listing, which leaves out the ignored ones that it merges over."""
    places = {q for p in wanted for q in (p, *_above(p))}
    return {p for p in places if _holds(tree, p)}.union(*(_below(tree, p) for p in wanted))


def _trial(tree: Path, rev: str) -> str:
    """The tree that merging ``rev`` in gives, conflicts as they would be written; "" from a git that
    has no such trial (before 2.38). Any other failure is no answer and raises."""
    args = ("merge-tree", "--write-tree", "--no-messages", "HEAD", rev)
    r = G.run(tree, *args)
    if r.code == USAGE:
        return ""
    if r.code not in (0, 1) or not r.out:
        raise G.GitError(f"git {' '.join(args)} failed: {r.err[-200:]}")
    return r.out.splitlines()[0].strip()


def _replayed(tree: Path, rev: str, *how: str) -> list[str]:
    """What git lists of each commit that a rebase onto ``rev`` replays, the oldest first."""
    commits = _git(tree, "rev-list", "--reverse", "--no-merges", f"{rev}..HEAD").out
    each = ("diff-tree", "--stdin", "--root", "--no-commit-id", "-r", *how)
    return _words(_git(tree, *each, z=True, input=f"{commits}\n".encode())) if commits else []


def _words(r: G.GitResult) -> list[str]:
    return [_name(w) for w in (r.out_bytes or b"").split(b"\0") if w]


def _moved(words: list[str]) -> list[tuple[str, str]]:
    """The folders that git's list of renames may lead from and to, each level that fits. More than git
    itself follows: it asks for the whole folder to be gone."""
    found = []
    for old, new in zip(words[1::3], words[2::3], strict=True):
        a, b, fits = Path(old).parent, Path(new).parent, True
        while a.name and fits:
            pair = (f"{a}/", "" if b == Path() else f"{b}/")
            if pair not in found:
                found.append(pair)
            fits = a.name == b.name
            a, b = a.parent, b.parent
    return found


def _in_turn(ours: list[tuple[str, str]], theirs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The renames of both sides in every order git may apply them: each of ``ours``, a commit's own, is
    merged with all of ``theirs``."""
    return [*theirs, *(m for own in ours for m in (own, *theirs))]


def _followed(paths: set[str], moved: list[tuple[str, str]]) -> set[str]:
    """``paths`` and where each goes when git lets it follow the folders that ``moved``, in turn."""
    for old, new in moved:
        paths = paths | {new + p[len(old) :] for p in paths if p.startswith(old)}
    return paths


def written(tree: Path, rev: str, *, rebase: bool = False) -> tuple[set[str], str]:
    """The paths that merging ``rev`` into ``tree`` writes, and the commit or tree that says what is put
    there: what git's own trial merge has that HEAD has not. Only the trial knows for sure that a file
    follows its renamed folder, or that an old file this side stopped tracking is not brought back.
    Without it, every path that either side wrote counts, and every folder it may have followed. So it
    does for a ``rebase``, which first puts all of ``rev`` into the tree, then each commit of this side,
    one that a later commit takes back included."""
    there, renames = "--diff-filter=d", ("--name-status", "-M", "--diff-filter=R")
    theirs, ours = f"HEAD...{rev}", f"{rev}...HEAD"
    result = _trial(tree, rev)
    if result and not rebase:
        return _diff(tree, there, "HEAD", result), result
    moved = _moved(_words(_git(tree, "diff", *renames, theirs, z=True)))
    if not rebase:
        paths = _diff(tree, there, theirs) | _diff(tree, there, ours)
        return _followed(
            paths, _in_turn(_moved(_words(_git(tree, "diff", *renames, ours, z=True))), moved)
        ), rev
    paths = set(_replayed(tree, rev, "--name-only", "--no-renames", there))
    paths |= _diff(tree, there, "HEAD", rev) | (
        _diff(tree, there, "HEAD", result) if result else set()
    )
    return _followed(paths, _in_turn(_moved(_replayed(tree, rev, *renames)), moved)), result or rev


def _settled(tree: Path, rev: str) -> dict[str, Blob]:
    """What a rebase onto ``rev`` puts in the tree and no replayed commit touches again: neither its path
    nor a folder that a rename of one of them, or of ``rev``, leaves or leads into: it takes files along
    and brings others."""
    renames = ("--name-status", "-M", "--diff-filter=R")
    theirs = _moved(_words(_git(tree, "diff", *renames, f"HEAD...{rev}", z=True)))
    moved = _in_turn(_moved(_replayed(tree, rev, *renames)), theirs)
    touched = _followed(set(_replayed(tree, rev, "--name-only", "--no-renames")), moved)
    folders = tuple(folder for pair in moved for folder in pair)
    return {
        p: blob
        for p, blob in _commit(tree, rev).items()
        if p not in touched and not p.startswith(folders)
    }


def lost_to(tree: Path, rev: str, *, rebase: bool = False) -> list[str]:
    """The files of ``tree`` that git does not track and that merging ``rev`` in would replace. One that
    says what is put there for good loses nothing. Raises `GitError` or `OSError` when that cannot be
    told."""
    paths, result = written(tree, rev, rebase=rebase)
    found = _in_the_way(tree, paths)
    found = found - set(_index(tree)) if found else found
    if not found:
        return []
    there = _settled(tree, rev) if rebase else _commit(tree, result)
    return sorted(
        p for p in found if p not in there or _on_disk(tree / p, tree, p, store=False) != there[p]
    )


def _ignored(tree: Path, files: list[str]) -> list[str]:
    """Those of ``files`` that git ignores; over any other untracked file git itself refuses to merge."""
    asked = b"".join(f.encode("utf-8", "surrogateescape") + b"\0" for f in files)
    r = G.run(tree, "check-ignore", "-z", "--stdin", z=True, input=asked)
    if r.code not in (0, 1):  # 1 is "none of them"
        raise G.GitError(f"git check-ignore failed: {r.err[-200:]}")
    said = {_name(f) for f in (r.out_bytes or b"").split(b"\0")}
    return [f for f in files if f in said]


def named(files: list[str]) -> str:
    """``files`` as a refusal names them."""
    more = f" and {len(files) - NAMED} more" if len(files) > NAMED else ""
    return ", ".join(files[:NAMED]) + more


def refusal(tree: Path, source: str) -> G.GitResult | None:
    """Why ``source`` is not merged into ``tree``, before git is started; None when nothing is lost."""
    try:
        files = lost_to(tree, source)
        files = _ignored(tree, files) if files else files
    except (G.GitError, OSError) as exc:
        why = f"could not tell which local files of {tree} the merge would replace: {exc}"
        return G.GitResult(GIT_REFUSED, "", why, attempted=False)
    if not files:
        return None
    why = (
        f"not merged: {source} has something else where {tree} has {named(files)}, which git ignores "
        "there and would replace without a word. Nothing was touched, and ddflow moves and deletes "
        "nothing there: move or rename what you want to keep, then merge again"
    )
    return G.GitResult(GIT_REFUSED, "", why, attempted=False)


# -- landing over files that already say what the merge writes --------------------
#
# git refuses to merge over an uncommitted file, also when its text is exactly what the merge puts there.
# Then nothing can be lost, and the lane that lands the file has no other way: the commit guard refuses a
# commit in that checkout without a lease. So when git has refused, and every uncommitted file in its way is
# the same as the merge result, content and mode, and so is what is staged of it, the files are moved into
# the git folder, the checkout is put to HEAD for them, and the merge runs again. If it fails, each file and
# what was staged of it is put back. One file that differs, and nothing is touched.
#
# Killed in between, nothing is lost either: what was moved is in the merge result git wrote, and in
# ``<git folder>/ddflow-same``.

FOLDER = "ddflow-same"


@dataclass
class Landed(G.GitResult):
    """A merge that went through over such files, and what to say of it."""

    note: str = ""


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
            if _is_there(kept) and not ours:
                left.append(f"{f.path} was written anew meanwhile, and yours is {kept}")
            elif _is_there(kept):
                at.parent.mkdir(parents=True, exist_ok=True)
                kept.replace(at)
            elif f.want is None and not ours:
                left.append(f"{f.path} was written anew meanwhile; it was gone before")
            elif f.want is None:  # only HEAD's version came back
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
    folder = unused_dir("", home)
    folder.mkdir()
    return folder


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
    except BaseException as exc:
        if left := _back(folder, tree, files):
            exc.add_note(left)
        raise
    return r, "" if r.ok else _back(folder, tree, files)


def _after(tree: Path, files: list[_Same], folder: Path) -> str:
    """What to say of a landing over ``files``, and tidy up. It happened, whatever goes wrong here."""
    said = f"{tree} had {named([f.path for f in files])} uncommitted, just as the merge writes it"
    try:
        if off := _not_landed(tree, files):
            return f"{said}; the merge left another version of {off}, and yours is in {folder}"
        rmtree(folder)
    except (G.GitError, OSError) as exc:
        return f"{said}; your copies are still in {folder}: {exc}"
    return f"{said}: landed over it"


def over_same(
    tree: Path, source: str, refused: G.GitResult, merge: Callable[[], G.GitResult]
) -> G.GitResult:
    """``refused``, or what ``merge`` answers when git refused only over files of ``tree`` that are
    already what merging ``source`` writes. Inside the checkout's merge lock only."""
    if refused.ok or not _overwritten(refused):
        return refused
    try:
        same, other = _judged(tree, source)
        folder = _folder(tree) if same and not other else None
    except (G.GitError, OSError) as exc:
        return _said(refused, f"Could not land over what the branch has too: {exc}")
    if folder is None:
        what = f"Not what the branch has there, or not as staged: {named(other)}."
        return _said(refused, what) if other else refused
    r, left = _again(tree, same, folder, merge)
    if r.ok:
        return Landed(**vars(r), note=_after(tree, same, folder))
    if left:
        return _said(r, left)
    rmtree(folder)
    return r
