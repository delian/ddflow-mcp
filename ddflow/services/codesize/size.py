"""The total-source ratchet: a change may not make the package's Python source bigger.

It compares the change with its own base (the fork point from the main branch), so there is
no shared number for parallel lanes to edit: each change pays for its own bytes, and the
total only goes down as changes that delete code land.

Raising it on purpose: add ONE new file `tests/code_size_raises/<item id>.toml` to the change:

    bytes = 4200
    reason = "why this code has to exist"

`bytes` is how much the change may add in all. Only raise files that are NEW in the change
count, so an old one licenses nothing. Deleting or merging code needs no file.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from ...adapters import git as G

#: The measured tree: every `.py` file under it, comments and docstrings included.
SOURCE = "ddflow"
#: One file per raise, so parallel changes never conflict.
RAISES = "tests/code_size_raises"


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


def raised(repo: Path, base: str) -> tuple[int, list[str]]:
    """(bytes the change's new raise files allow, what is wrong with them)."""
    total, bad = 0, []
    for path in _new_raises(repo, base):
        name = f"{RAISES}/{path.name}"
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            bad.append(f"{name} cannot be read: {exc}")
            continue
        size, reason = data.get("bytes"), data.get("reason")
        if type(size) is not int or size <= 0:
            bad.append(f"{name}: `bytes` must be a positive integer")
        elif not isinstance(reason, str) or len(reason.split()) <= 1:
            bad.append(f"{name}: `reason` must say why the code has to exist")
        else:
            total += size
    return total, bad


def problems(repo: Path, base: str = "") -> list[str]:
    """What breaks the ratchet for the work tree against ``base`` (default: `base_commit`);
    [] when it holds."""
    base = base or base_commit(repo)
    before, now = base_total(repo, base), tree_total(repo)
    allowed, bad = raised(repo, base)
    if now - before > allowed:
        bad.append(
            f"{SOURCE}/**/*.py grew by {now - before} bytes ({before} -> {now}); this change may "
            f"add {allowed}. Delete or reuse code, or raise it on purpose: add "
            f'{RAISES}/<item id>.toml with `bytes = {now - before}` and `reason = "..."`.'
        )
    return bad
