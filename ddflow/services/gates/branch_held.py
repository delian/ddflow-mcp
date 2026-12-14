"""A ci verdict is about the commit it tested: it must hold the head it is recorded for.

Bug Bci-tested-base: a nested `ci run` swapped its own tree for the primary, tested main
(no test selected) and the branch was recorded PASSED. Asked in three places: the command
gate (before the result cache keeps it), `gate run ci` (against the item's branch head) and
`ci run` for an item."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...adapters import git as G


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
