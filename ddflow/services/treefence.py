"""Coherent Git tree identity for lease recovery fences.

This small dependency-light service stays outside both the recovery controller and the
lease-measurement package so they can share it without circular or delayed imports. All
process, filesystem and hashing work goes through the existing worktree and digest ports.
"""

from __future__ import annotations

from pathlib import Path

from ..adapters.digest import content_digest
from ..infra import worktree as W


def tree_snapshot(repo: Path, worktree: str, branch: str) -> tuple[str, str]:
    """One measured HEAD/content pair; HEAD movement during the probe means unknown."""
    head = _tree_head(repo, worktree, branch)
    digest = _tree_fingerprint(repo, worktree)
    return (head, digest) if head == _tree_head(repo, worktree, branch) else ("", "")


def _tree_fingerprint(repo: Path, worktree: str) -> str:
    """Git-only identity of every measured tracked/untracked content, never its raw data.

    A binary HEAD diff covers tracked paths, modes, staged and unstaged content. Git's
    read-only blob hashes then cover non-cache untracked/ignored paths. Empty output means
    an unmeasurable tree, never permission to abandon unknown content.
    """
    wt = W.load_path(repo, worktree) if worktree else None
    if wt is None or not wt.exists():
        return ""
    tracked = W.git(wt, "diff", "--binary", "--no-ext-diff", "HEAD", "--", binary=True)
    names = W.git_paths(wt, "ls-files", "--others", "--exclude-standard")
    ignored = W.git_paths(wt, "ls-files", "--others", "--ignored", "--exclude-standard")
    if not tracked.ok or names is None or ignored is None:
        return ""
    names = sorted({name for name in (*names, *ignored) if not W.is_cache(name)})
    hashed = W.git(wt, "hash-object", "--", *names, binary=True) if names else None
    if hashed is not None and (not hashed.ok or len(hashed.out.splitlines()) != len(names)):
        return ""
    paths = b"".join(name.encode("utf-8", "surrogatepass") + b"\0" for name in names)
    material = b"\0paths\n" + paths
    if hashed is not None:
        material += b"\0blobs\n" + hashed.out_bytes
    return content_digest(tracked.out_bytes + material)


def _tree_head(repo: Path, worktree: str, branch: str) -> str:
    """The measured tree's HEAD, or its branch tip when the tree is already gone."""
    wt = W.load_path(repo, worktree) if worktree else None
    if wt is not None and wt.exists():
        return W.head_sha(wt)
    if not branch:
        return ""
    answer = W.git(repo, "rev-parse", "--verify", branch)
    return answer.out.strip() if answer.ok else ""
