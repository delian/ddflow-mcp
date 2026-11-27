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


# Structural protocol/process bounds, below ordinary POSIX argument budgets. These are not
# provider or mode knobs: raising them would change universal command-safety guarantees.
_MAX_HASH_PATHS = 256
_MAX_HASH_CHARS = 60_000


def _tree_fingerprint(repo: Path, worktree: str) -> str:
    """Bounded metadata and working-content identity, never a binary patch dump.

    Git's raw diff supplies tracked OIDs, modes, paths and staged state. Working-content
    hashes add actual files (including non-cache untracked/ignored ones) in bounded argv
    batches. Unknown/unreadable output fails closed. Nothing here assumes a small binary.
    """
    wt = W.load_path(repo, worktree) if worktree else None
    if wt is None or not wt.exists():
        return ""
    tracked = W.git(
        wt, "diff", "--raw", "--no-abbrev", "--no-ext-diff", "-z", "HEAD", "--", binary=True
    )
    names = W.git_paths(wt, "ls-files", "--others", "--exclude-standard")
    ignored = W.git_paths(wt, "ls-files", "--others", "--ignored", "--exclude-standard")
    status = W.status(wt)
    if not tracked.ok or names is None or ignored is None or status is None:
        return ""
    # Untracked/ignored directories may be collapsed by status. ls-files already expands
    # those entries to real files; raw diff carries deleted paths, not a missing-file hash.
    candidates = {entry.path for entry in status if entry.xy not in {"??", "!!"}}
    fields = _existing_work_paths(wt, candidates)
    if fields is None:
        return ""
    fields.update(names)
    fields.update(ignored)
    ordered = sorted(field for field in fields if not W.is_cache(field))
    blobs = []
    for batch in _hash_batches(ordered):
        answer = W.git(wt, "hash-object", "--", *batch, binary=True)
        if not answer.ok or len(answer.out.splitlines()) != len(batch):
            return ""
        blobs.append(answer.out_bytes)
    paths = b"".join(name.encode("utf-8", "surrogatepass") + b"\0" for name in ordered)
    material = b"\0paths\n" + paths + b"\0blobs\n" + b"".join(blobs)
    return content_digest(tracked.out_bytes + material)


def _existing_work_paths(wt: Path, candidates: set[str]) -> set[str] | None:
    """Include present files/symlinks only; never mistake a measurement error for deletion."""
    present = set()
    for name in candidates:
        try:
            (wt / name).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        present.add(name)
    return present


def _hash_batches(names: list[str]) -> list[list[str]]:
    """At most 256 paths or 60K path characters per process invocation."""
    groups, group, characters = [], [], 0
    for name in names:
        width = len(name) + 1
        if group and (len(group) == _MAX_HASH_PATHS or characters + width > _MAX_HASH_CHARS):
            groups.append(group)
            group, characters = [], 0
        group.append(name)
        characters += width
    if group:
        groups.append(group)
    return groups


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
