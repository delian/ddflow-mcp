"""Coherent Git tree identity for lease recovery fences.

This small dependency-light service stays outside both the recovery controller and the
lease-measurement package so they can share it without circular or delayed imports. All
process, filesystem and hashing work goes through the existing worktree and digest ports.
"""

from __future__ import annotations

import stat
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
    """Bounded metadata and working-content identity, never a binary patch dump."""
    wt = W.load_path(repo, worktree) if worktree else None
    if wt is None or not wt.exists():
        return ""
    facts = _fingerprint_facts(wt)
    if facts is None:
        return ""
    material = _working_material(wt, facts[1])
    if material is None:
        return ""
    return content_digest(facts[0] + material)


def _fingerprint_facts(wt: Path) -> tuple[bytes, set[str]] | None:
    """Read raw tracked OIDs/modes/stage data and gather candidate working paths."""
    tracked = W.git(
        wt, "diff", "--raw", "--no-abbrev", "--no-ext-diff", "-z", "HEAD", "--", binary=True
    )
    names = W.git_paths(wt, "ls-files", "--others", "--exclude-standard")
    ignored = W.git_paths(wt, "ls-files", "--others", "--ignored", "--exclude-standard")
    status = W.status(wt)
    if not tracked.ok or names is None or ignored is None or status is None:
        return None
    # Raw diff carries deleted paths and gitlinks. Hash readable regular files; encode
    # symlink targets without following them, including a dangling target.
    candidates = {
        entry.path for entry in status if entry.xy not in {"??", "!!"} and "D" not in entry.xy
    }
    candidates.update(names)
    candidates.update(ignored)
    return tracked.out_bytes, candidates


def _working_material(wt: Path, candidates: set[str]) -> bytes | None:
    """Produce bounded working-content evidence, or None for an unmeasurable tree."""
    measured = _existing_work_paths(wt, candidates)
    if measured is None:
        return None
    regular, links = measured
    ordered = sorted(field for field in candidates if not W.is_cache(field))
    blobs = []
    for batch in _hash_batches(sorted(field for field in regular if not W.is_cache(field))):
        answer = W.git(wt, "hash-object", "--", *batch, binary=True)
        if not answer.ok or len(answer.out.splitlines()) != len(batch):
            return None
        blobs.append(answer.out_bytes)
    paths = b"".join(name.encode("utf-8", "surrogatepass") + b"\0" for name in ordered)
    linked = b"".join(
        name.encode("utf-8", "surrogatepass")
        + b"\0"
        + target.encode("utf-8", "surrogatepass")
        + b"\0"
        for name, target in sorted(links.items())
    )
    return b"\0paths\n" + paths + b"\0blobs\n" + b"".join(blobs) + b"\0links\n" + linked


def _existing_work_paths(wt: Path, candidates: set[str]) -> tuple[set[str], dict[str, str]] | None:
    """Separate regular files and literal symlink targets; leave gitlinks to raw diff.

    ``lstat`` never follows the symlink. Missing tracked deletions are skipped, directories
    (including submodules) remain identified by raw diff, and special/error entries fail
    closed rather than being misreported as an ordinary deletion.
    """
    regular: set[str] = set()
    links: dict[str, str] = {}
    for name in candidates:
        path = wt / name
        try:
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                links[name] = path.readlink().as_posix()
            elif stat.S_ISREG(mode):
                regular.add(name)
            elif stat.S_ISDIR(mode):
                # A directory is a tracked gitlink ONLY when the outer index says 160000.
                # Embedded-but-untracked repos stay unmeasurable, however clean they look.
                indexed = W.git(wt, "--literal-pathspecs", "ls-files", "--stage", "--", name)
                if not indexed.ok or not indexed.out.startswith("160000 "):
                    return None
                top = W.git(path, "rev-parse", "--show-toplevel")
                nested = W.status(path)
                if not top.ok or Path(top.out.strip()).resolve() != path.resolve():
                    return None
                if nested is None or nested:
                    return None
            else:
                return None
        except FileNotFoundError:
            continue
        except OSError:
            return None
    return regular, links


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
