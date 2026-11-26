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


def claim_snapshot(lease) -> dict:
    """The exact owner/epoch facts captured for a later expiry, also for no lease."""
    return {
        "lease_event": lease.event if lease is not None else "",
        "holder": lease.holder if lease is not None else "",
        "renewed_at": lease.renewed_at if lease is not None else 0.0,
    }


def claim_mismatch(lease, expected: dict, now: float, grace_s: int) -> str:
    """Any change of claimant/epoch or a still-live claim forbids the stale expiry."""
    if expected["lease_event"]:
        if lease is None:
            return "claim changed since the recovery scan: its owner was released"
        identity = (
            lease.event == expected["lease_event"]
            and lease.holder == expected["holder"]
            and lease.renewed_at == expected["renewed_at"]
        )
        if not identity:
            return "claim changed since the recovery scan: the exact lease event differs"
        if lease.live(now, grace_s):
            return "claim is live after renewal or takeover; the stale expiry was not applied"
    elif lease is not None:
        return "claim changed since the recovery scan: another owner took the item"
    return ""


def tree_evidence(rec) -> dict:
    """The already-measured tree/branch facts a fenced effect must find unchanged."""
    return {
        "worktree": rec.worktree,
        "adopted": rec.adopted,
        "dirty_files": rec.dirty_files,
        "unmerged_commits": rec.unmerged_commits,
        "behind": rec.behind,
        "code_behind": rec.code_behind,
        "head": rec.head_sha,
        "dirty_digest": rec.dirty_digest,
    }


def tree_mismatch(rec, expected: dict, *, check_drift: bool = False) -> str:
    """Refuse changed, adopted or unmeasurable tree content/commit/drift snapshots."""
    if rec.adopted or expected["adopted"]:
        return "adopted trees are never changed by an automatic recovery pass"
    if rec.salvageable is None:
        return "tree is unmeasurable since the recovery scan; nothing was expired or abandoned"
    for field in ("worktree", "dirty_files", "unmerged_commits"):
        if getattr(rec, field) != expected[field]:
            return f"tree changed since the recovery scan: {field} differs"
    if rec.head_sha != expected["head"]:
        return "tree changed since the recovery scan: HEAD differs"
    fingerprint = rec.dirty_digest
    if not fingerprint and (rec.worktree or expected["dirty_digest"]):
        return "tree is unmeasurable since the recovery scan; its content was not compared"
    if fingerprint != expected["dirty_digest"]:
        return "tree changed since the recovery scan: dirty content or paths differ"
    if check_drift:
        for field in ("behind", "code_behind"):
            if getattr(rec, field) != expected[field]:
                return f"tree changed since the recovery scan: {field} differs"
    elif rec.dirty_files != 0:
        return "tree changed since the recovery scan: new uncommitted content is present"
    return ""
