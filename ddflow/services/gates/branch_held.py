"""A ci verdict is about the commit it tested: it must hold the head it is recorded for.

Bug Bci-tested-base: a nested `ci run` swapped its own tree for the primary, tested main
(no test selected) and the branch was recorded PASSED. Asked in three places: the command
gate (before the result cache keeps it), `gate run ci` (against the item's branch head) and
`ci run` for an item."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

from ...adapters import git as G
from ...core import globs
from .evidence import (
    TreeEntries,
    commit_tree_entries,
    content_id,
    tree_identity,
    worktree_entries,
)


def untested(repo: Path, head: str, tested: str, *, failed: bool = False) -> str:
    """Why a run of ``tested`` says nothing about ``head``; "" when ``tested`` holds it (or
    there is no head to hold). A commit git cannot compare is not shown to hold it. A
    ``failed`` run that reached no tree (a conflict) keeps its own verdict."""
    if (
        not head
        or (failed and not tested)
        or (tested and G.run(repo, "merge-base", "--is-ancestor", head, tested).ok)
    ):
        return ""
    what = tested[:12] or "an unknown commit"
    return (
        f"ci tested {what}, which does not contain {head[:12]}: nothing was verified about "
        "that commit, so this is not a pass"
    )


def off_branch(repo: Path, branch: str, tip: str, tested: str, *, failed: bool = False) -> str:
    """`untested` for an item that records ``branch``, whose head is ``tip``. A branch git
    cannot resolve (``tip`` "") is not nothing to hold: what it holds is unknown, so no run is
    shown to have tested it (B-ci-branch-guard-skips-unresolved-branch)."""
    if tip:
        return untested(repo, tip, tested, failed=failed)
    if failed and not tested:
        return ""
    return (
        f"the item's branch {branch} cannot be resolved: nothing was verified about it, "
        "so this is not a pass"
    )


def hold_ci_run(cwd: Path, head: str, outcome: str, ev: dict[str, Any]) -> str:
    """``outcome`` of a command gate run in ``cwd``, or ``unavailable`` (with the reason in
    ``ev``) when the ci run it reports tested a commit without ``head``, the HEAD of ``cwd``
    BEFORE the command ran (the command can move it)."""
    run = ev.get("ci_run")
    if not run or outcome == "unavailable":
        return outcome
    if why := untested(cwd, head, run.get("tested_sha", ""), failed=outcome == "failed"):
        outcome, ev["reason"] = "unavailable", why
    return outcome


class Started(NamedTuple):
    """The tree a command gate's run began on (B-ci-pass-stored-under-edits-made-during-run)."""

    identity: str  #: as `tree_identity` spells it
    head: str
    #: Every file as it was, when the tree was not clean; a clean one is ``head``'s.
    entries: TreeEntries | None
    untracked: frozenset[str]


def tree_at_start(cwd: Path, head: str) -> Started:
    identity = tree_identity(cwd)
    if identity.endswith("+clean"):
        return Started(identity, head, None, frozenset())
    entries = worktree_entries(cwd)
    seen = G.run(cwd, "ls-files", "-z", "--others", "--exclude-standard", "--full-name", ":/")
    if entries is None or not seen.ok:
        return Started(identity, head, None, frozenset())
    if identity.partition("+")[2].startswith("st:"):
        # one read for the name and the files, so no edit falls between them
        identity = f"{head[:12]}+{content_id(entries)}"
    return Started(identity, head, entries, frozenset(seen.out.split("\0")) - {""})


def _moved(cwd: Path, started: Started, work: Sequence[str]) -> list[str] | None:
    """The files that changed or went since ``started`` and that the command read as they were:
    one git tracked, or one inside ``work`` (the item's globs: a file written there during the
    run is the item's work, not the run's output). None when it cannot be told."""
    before = started.entries
    if before is None and started.identity.endswith("+clean"):
        before = commit_tree_entries(cwd, started.head)
    now = worktree_entries(cwd) if before is not None else None
    if before is None or now is None:
        return None
    tracked = before.keys() - started.untracked
    return sorted(
        p
        for p in before.keys() | now.keys()
        if before.get(p) != now.get(p) and (p in tracked or any(globs.match(p, g) for g in work))
    )


def hold_tree(
    cwd: Path, started: Started, outcome: str, ev: dict[str, Any], work: Sequence[str] = ()
) -> str:
    """Make ``ev["tree_sha"]`` name the tree that was TESTED, not the one the run left behind,
    and return the outcome that tree supports.

    A run that reports a `ci run` tested an export of the commit: that commit is its tree,
    whatever the working tree holds. Any other command read the working tree: its evidence
    names the tree it started on, so what appeared meanwhile is not counted as tested. When a
    file git tracked, or one inside ``work``, changed during the run, the command saw part of
    each version and the run is ``unavailable``. Other files a run adds, ignored ones and
    `.ddflow/` do not do that. A file changed and put back before the run ends is not seen."""
    after = ev.get("tree_sha", "")
    exported = bool(ev.get("ci_run")) and bool(started.head)
    tested = f"{started.head[:12]}+clean" if exported else started.identity
    if not tested or after == tested:
        return outcome
    ev["tree_sha"] = tested
    if exported or after == started.identity:
        return outcome
    ev["tree_sha_end"] = after
    changed = _moved(cwd, started, work)
    if not changed:  # None: which files moved cannot be told; the start identity is what is kept
        return outcome
    ev["changed_during_run"] = changed[:_NAMED]
    if outcome not in ("passed", "partial"):
        return outcome
    ev["reason"] = (
        f"{len(changed)} file(s) of the item or tracked by git changed while the command ran "
        f"({', '.join(changed[:5])}), so it tested neither version: run the gate again when they "
        "hold still (a file the command rewrites itself belongs in .gitignore)"
    )
    return "unavailable"


#: How many changed paths the evidence names.
_NAMED = 50
