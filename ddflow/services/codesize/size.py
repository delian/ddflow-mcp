"""The total-source ratchet: a change may not make the package's Python source bigger.

It compares the change with its own base (the fork point from the main branch), so there is
no shared number for parallel lanes to edit: each change pays for its own bytes, and the
total only goes down as changes that delete code land.

Raising it on purpose: add ONE new file `tests/code_size_raises/<item id>.toml` to the change:

    bytes = 4200
    reason = "why this code has to exist"

`bytes` is how much the change adds in all; a number more than `MARGIN` above that is refused, since it
would let the change grow unseen (B-size-raise-accepts-any-number). Only raise files that are NEW in the change
count, so an old one licenses nothing. Deleting or merging code needs no file.
"""

from __future__ import annotations

from pathlib import Path

from ...adapters import git as G
from ...adapters import toml as TOML

#: The measured tree: every `.py` file under it, comments and docstrings included.
SOURCE = "ddflow"
#: One file per raise, so parallel changes never conflict.
RAISES = "tests/code_size_raises"
#: Bytes a raise may be above the growth: a line taken out later needs no new number. A constant, as the
#: two above: this guard is a check of ddflow's own repository, which no other project runs.
MARGIN = 200


def base_commit(repo: Path, branches: tuple[str, ...] = ("main", "origin/main")) -> str:
    """Where this change forked from the main branch; RuntimeError when git cannot say.

    Of several answers the newest wins: a local branch left behind its remote would
    otherwise charge this change for what others landed since."""
    found = ""
    for branch in branches:
        r = G.run(repo, "merge-base", "HEAD", branch)
        if r.ok and r.out.strip() and (not found or G.is_ancestor(repo, found, r.out.strip())):
            found = r.out.strip()
    if not found:
        raise RuntimeError(f"cannot measure: no merge base with any of {', '.join(branches)}")
    return found


def _measured(content: bytes) -> int:
    """Bytes with line ends counted as LF, the same on both sides: neither a CRLF checkout
    nor a CRLF blob can then look like growth or hide it."""
    return len(content.replace(b"\r\n", b"\n"))


def base_total(repo: Path, base: str) -> int:
    """Bytes of the source at ``base``."""
    try:
        shas = [
            sha
            for _mode, sha, path, _size in G.tree_entries(repo, base)
            if path.startswith(f"{SOURCE}/") and path.endswith(".py")
        ]
        blobs = G.read_blobs(repo, shas)
    except G.GitError as exc:
        raise RuntimeError(f"cannot measure: git cannot read {base!r}: {exc}") from exc
    return sum(_measured(blobs[sha]) for sha in shas)


def tree_total(repo: Path) -> int:
    """Bytes of the source in the work tree (tracked, and new but not ignored)."""
    listed = G.files(repo, pathspec=(SOURCE,))
    if listed is None:
        raise RuntimeError(f"cannot measure: git cannot list the files of {repo}")
    total = 0
    for rel in listed:
        if not rel.endswith(".py"):
            continue
        try:
            total += _measured((repo / rel).read_bytes())
        except FileNotFoundError:  # listed, deleted in the work tree
            continue
    return total


def _new_raises(repo: Path, base: str) -> list[Path]:
    """The raise files this change adds."""
    r = G.run(repo, "ls-tree", "-r", "--name-only", base, "--", RAISES)
    if not r.ok:
        raise RuntimeError(f"cannot measure: git cannot list {base!r}: {r.err.strip()}")
    old = set(r.out.splitlines())
    return [p for p in sorted((repo / RAISES).glob("*.toml")) if f"{RAISES}/{p.name}" not in old]


def item_of(repo: Path, base: str) -> str:
    """The item being measured: the checked-out `ddflow/<id>` branch, or, in a detached tree
    (ci), the one such branch at HEAD or at a parent of a merge; else "<item id>"."""
    prefix = "refs/heads/ddflow/"
    here = G.run(repo, "symbolic-ref", "-q", "HEAD")
    if here.ok:  # attached: the branch says, and a branch of another kind names no item
        ref = here.out.strip()
        return ref.removeprefix(prefix) if ref.startswith(prefix) else "<item id>"
    merge = G.commit_of(repo, "HEAD^2")
    found: set[str] = set()
    for sha in (G.commit_of(repo, rev) for rev in (("HEAD", "HEAD^1") if merge else ("HEAD",))):
        found |= _branches_at(repo, sha, base, prefix)
    found |= _branches_at(repo, merge, base, prefix)
    return found.pop().removeprefix(prefix) if len(found) == 1 else "<item id>"


def _branches_at(repo: Path, sha: str, base: str, prefix: str) -> set[str]:
    if not sha or sha == base:  # a branch just claimed points at its base too
        return set()
    r = G.run(repo, "for-each-ref", "--points-at", sha, "--format=%(refname)", prefix)
    return set(r.out.split())


def _allowance(path: Path) -> tuple[int, str]:
    """(bytes one raise file allows, what is wrong with it): 0 when anything is."""
    name = f"{RAISES}/{path.name}"
    try:
        data = TOML.DEFAULT.read(path)
    except (OSError, ValueError) as exc:
        return 0, f"{name} cannot be read: {exc}"
    size, reason = data.get("bytes"), data.get("reason")
    if type(size) is not int or size <= 0:
        return 0, f"{name}: `bytes` must be a positive integer"
    if not isinstance(reason, str) or len(reason.split()) <= 1:
        return 0, f"{name}: `reason` must say why the code has to exist"
    return size, ""


def raised(repo: Path, base: str) -> tuple[int, list[str]]:
    """(bytes the change's new raise files allow, what is wrong with them)."""
    found = [_allowance(path) for path in _new_raises(repo, base)]
    return sum(size for size, _ in found), [bad for _, bad in found if bad]


def _refusal(repo: Path, base: str, before: int, now: int, allowed: int) -> str:
    """The growth, the raise file to write and its exact content."""
    name = f"{RAISES}/{item_of(repo, base)}.toml"
    # What that file already allows: the new content replaces it, it does not add to it.
    own = sum(_allowance(p)[0] for p in _new_raises(repo, base) if f"{RAISES}/{p.name}" == name)
    return (
        f"{SOURCE}/**/*.py grew by {now - before} bytes ({before} -> {now}); this change may "
        f"add {allowed}. Delete or reuse code, or raise it on purpose: write {name} with "
        f"exactly these two lines, saying why in place of <why> (at least two words):\n"
        f'bytes = {now - before - allowed + own}\nreason = "<why>"'
    )


def _is_batch(repo: Path, base: str) -> bool:
    """Whether the tree holds more than one change (the merge queue's batch): more than one merge since
    ``base`` of something that is not on the main branch. The first parent is where it was merged to."""
    r = G.run(repo, "rev-list", "--merges", "--parents", f"{base}..HEAD")
    merged = [line.split()[2:] for line in r.out.splitlines()] if r.ok else []
    return sum(any(not G.is_ancestor(repo, p, base) for p in ps) for ps in merged) > 1


def _too_much(repo: Path, base: str, allowed: int, added: int) -> str:
    """That the raise files allow more than the change adds, and all that is to be done about it."""
    new = [f"{RAISES}/{p.name}" for p in _new_raises(repo, base)]
    name = f"{RAISES}/{item_of(repo, base)}.toml"
    name = name if name in new else new[0]
    gone = new if added <= 0 else [n for n in new if n != name]
    todo = [f"delete {', '.join(gone)}"] if gone else []
    if added > 0:
        todo.append(
            f"write {name} with exactly these two lines, saying why in place of <why>:\n"
            f'bytes = {added}\nreason = "<why>"'
        )
    return (
        f"the new raise files allow {allowed} bytes and this change adds {added}: a raise is what the "
        f"change adds, so that it cannot grow further unseen. To repair it, {' and '.join(todo)}"
    )


def problems(repo: Path, base: str = "") -> list[str]:
    """What breaks the ratchet for the work tree against ``base`` (default: `base_commit`);
    [] when it holds."""
    base = base or base_commit(repo)
    before, now = base_total(repo, base), tree_total(repo)
    allowed, bad = raised(repo, base)
    if now - before > allowed:
        bad.append(_refusal(repo, base, before, now, allowed))
    elif allowed > max(0, now - before) + MARGIN and not _is_batch(repo, base):
        # not of a batch: one change can delete what another adds, and each was judged on its own before
        bad.append(_too_much(repo, base, allowed, now - before))
    return bad
