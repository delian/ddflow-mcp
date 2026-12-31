"""A ci verdict is about the commit it tested: it must hold the head it is recorded for.

Bug Bci-tested-base: a nested `ci run` swapped its own tree for the primary, tested main
(no test selected) and the branch was recorded PASSED. Asked in three places: the command
gate (before the result cache keeps it), `gate run ci` (against the item's branch head) and
`ci run` for an item."""

from __future__ import annotations

from pathlib import Path
from typing import Any, NamedTuple

from ...adapters import git as G
from .evidence import TreeEntries, commit_tree_entries, tree_identity, worktree_entries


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

    identity: str  #: `tree_identity`
    head: str
    #: The tracked files as they were, when the tree was not clean; a clean one is ``head``'s.
    tracked: TreeEntries | None


def _tracked_entries(cwd: Path) -> TreeEntries | None:
    entries = worktree_entries(cwd)
    seen = G.run(cwd, "ls-files", "-z", "--others", "--exclude-standard", "--full-name", ":/")
    if entries is None or not seen.ok:
        return None
    untracked = set(seen.out.split("\0"))
    return {p: e for p, e in entries.items() if p not in untracked}


def tree_at_start(cwd: Path, head: str) -> Started:
    identity = tree_identity(cwd)
    dirty = not identity.endswith("+clean")
    return Started(identity, head, _tracked_entries(cwd) if dirty else None)


def hold_tree(cwd: Path, started: Started, outcome: str, ev: dict[str, Any]) -> str:
    """Make ``ev["tree_sha"]`` name the tree that was TESTED, not the one the run left behind,
    and return the outcome that tree supports.

    A run that reports a `ci run` tested an export of the commit: that commit is its tree,
    whatever the working tree holds. Any other command read the working tree: its evidence
    names the tree it started on, so what appeared meanwhile is not counted as tested. When a
    file git tracked was changed or removed during the run, the command saw part of each
    version and the run is ``unavailable``. Files a run adds, ignored ones and `.ddflow/` do
    not do that."""
    after = ev.get("tree_sha", "")
    exported = bool(ev.get("ci_run")) and bool(started.head)
    tested = f"{started.head[:12]}+clean" if exported else started.identity
    if not tested or after == tested:
        return outcome
    ev["tree_sha"] = tested
    if exported or after == started.identity:
        return outcome
    ev["tree_sha_end"] = after
    before = started.tracked
    if before is None and started.identity.endswith("+clean"):
        before = commit_tree_entries(cwd, started.head)
    now = worktree_entries(cwd) if before is not None else None
    if before is None or now is None:
        return outcome  # which files moved cannot be told: the start identity is what is kept
    changed = sorted(p for p, entry in before.items() if now.get(p) != entry)
    if not changed:
        return outcome
    ev["changed_during_run"] = changed[:_NAMED]
    if outcome not in ("passed", "partial"):
        return outcome
    ev["reason"] = (
        f"{len(changed)} tracked file(s) changed while the command ran ({', '.join(changed[:5])}), "
        "so it tested neither version: run the gate again when they hold still (a file the "
        "command rewrites itself belongs in .gitignore)"
    )
    return "unavailable"


#: How many changed paths the evidence names.
_NAMED = 50
