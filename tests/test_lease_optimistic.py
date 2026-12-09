"""Optimistic concurrency: disjoint hunks of one file may be edited by two agents (DX-lease-hunk-optimistic).

A per-file lease mostly guards a merge conflict git can already auto-resolve: two branches
editing DISJOINT hunks of one file merge cleanly, so the lease only needs to order the
merges, not serialise the edits. When `[locks].optimistic` is on, a plain claim whose globs
overlap a live holder's on a non-generated file is GRANTED when a `git merge-tree` probe shows
the holder's branch merges cleanly into the base, and the overlapping glob is recorded
`optimistic` on the lease; it is still refused when the merge would really conflict, when the
holder's branch cannot be found, or when the knob is off (D-lease-overlap-only-by-break).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import probe as PR


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _tasks(repo: Path) -> None:
    """A phase with two tasks, both declaring `shared.txt`."""
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "A", {"parent": "P1", "title": "a", "globs": ["shared.txt"]})
    log.append("task.added", "B", {"parent": "P1", "title": "b", "globs": ["shared.txt"]})


def _optimistic_on(repo: Path) -> None:
    (repo / ".ddflow").mkdir(exist_ok=True)
    with (repo / ".ddflow" / "config.toml").open("a") as f:
        f.write("\n[locks]\noptimistic = true\n")


def _branch_edit(repo: Path, name: str, path: str, old: str, new: str) -> None:
    """Create `repo`'s branch ``name`` at main, rewrite ``old`` to ``new`` in ``path``.

    Leaves the working tree back on main, nothing staged."""
    _git(repo, "checkout", "-q", "-b", name, "main")
    (repo / path).write_text((repo / path).read_text().replace(old, new, 1))
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", f"{name}: {path}")
    _git(repo, "checkout", "-q", "main")


@pytest.mark.parametrize("reclaim", [False, True])
def test_a_clean_merge_grants_the_overlapping_claim(repo: Path, reclaim: bool) -> None:
    (repo / "shared.txt").write_text("one\ntwo\nthree\n")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-qm", "shared")
    _tasks(repo)
    _optimistic_on(repo)
    _branch_edit(repo, "ddflow/A", "shared.txt", "three\n", "three\nfour\n")  # appends a line
    assert LC.claim(repo, "A", agent="a", no_worktree=True).exit == 0
    if reclaim:
        assert LC.claim(repo, "B", agent="b", globs="other.txt", no_worktree=True).exit == 0
    out = LC.claim(repo, "B", agent="b", globs="shared.txt" if reclaim else "", no_worktree=True)
    assert out.exit == 0, out.reason
    st = fold(EventLog(repo, "r").read_all())
    assert st.items["B"].lease is not None
    assert st.items["B"].lease.optimistic == ["shared.txt"], st.items["B"].lease


def test_the_knob_off_keeps_the_plain_refusal(repo: Path) -> None:
    (repo / "shared.txt").write_text("one\n")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-qm", "shared")
    _tasks(repo)
    _branch_edit(repo, "ddflow/A", "shared.txt", "one\n", "one\ntwo\n")
    assert LC.claim(repo, "A", agent="a", no_worktree=True).exit == 0
    out = LC.claim(repo, "B", agent="b", no_worktree=True)
    assert out.exit == 3, out.reason


@pytest.mark.parametrize("reclaim", [False, True])
def test_a_real_conflict_between_two_branches_stays_exclusive(repo: Path, reclaim: bool) -> None:
    """The probe compares the TWO branches: a claimant that already has a branch editing the
    same line is refused, even though each branch alone merges cleanly into main."""
    (repo / "shared.txt").write_text("x\n")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-qm", "shared")
    _tasks(repo)
    _optimistic_on(repo)
    _branch_edit(repo, "ddflow/A", "shared.txt", "x\n", "A\n")  # A: x -> A (clean vs main)
    _branch_edit(repo, "ddflow/B", "shared.txt", "x\n", "B\n")  # B: x -> B (clean vs main)
    assert LC.claim(repo, "A", agent="a", no_worktree=True).exit == 0
    if reclaim:
        assert LC.claim(repo, "B", agent="b", globs="other.txt", no_worktree=True).exit == 0
    out = LC.claim(repo, "B", agent="b", globs="shared.txt" if reclaim else "", no_worktree=True)
    assert out.exit == 3, "granted although ddflow/A and ddflow/B conflict on the same line"
    assert "shared.txt" in out.reason and "A" in out.reason, out.reason


def test_an_unknown_holder_branch_fails_closed(repo: Path, monkeypatch) -> None:
    (repo / "shared.txt").write_text("one\n")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-qm", "shared")
    _tasks(repo)
    _optimistic_on(repo)
    _branch_edit(repo, "ddflow/A", "shared.txt", "one\n", "one\nA\n")
    assert LC.claim(repo, "A", agent="a", no_worktree=True).exit == 0
    real_tip = PR.tip

    # A holds shared.txt but git cannot resolve its branch (a timeout, not "no such branch"):
    # the probe cannot answer, so B stays refused.
    def tip(repo: Path, ref: str, timeout_s: float) -> tuple[str, str]:
        if ref == "ddflow/A":
            return "", "git timed out"
        return real_tip(repo, ref, timeout_s)

    monkeypatch.setattr(PR, "tip", tip)
    out = LC.claim(repo, "B", agent="b", no_worktree=True)
    assert out.exit == 3, out.reason


def test_an_unborn_holder_branch_is_probed_as_the_default_branch(repo: Path) -> None:
    """A holder with no branch yet forks from the default branch, like a fresh claimant, so
    two fresh claims on one file are shared (3be8dfe8d)."""
    (repo / "shared.txt").write_text("one\n")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-qm", "shared")
    _tasks(repo)
    _optimistic_on(repo)
    assert LC.claim(repo, "A", agent="a", no_worktree=True).exit == 0
    assert LC.claim(repo, "B", agent="b", no_worktree=True).exit == 0


def test_a_claimant_side_the_probe_cannot_resolve_fails_closed(repo: Path, monkeypatch) -> None:
    """A claimant whose own branch tip cannot be resolved (a probe timeout) is refused,
    never granted optimistically against the default branch standing in for it."""
    (repo / "shared.txt").write_text("one\n")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-qm", "shared")
    _tasks(repo)
    _optimistic_on(repo)
    _branch_edit(repo, "ddflow/A", "shared.txt", "one\n", "one\nA\n")
    assert LC.claim(repo, "A", agent="a", no_worktree=True).exit == 0
    # B's branch edits the SAME line A did: a fallback to main would probe clean (each
    # branch alone merges into main) and wrongly grant, but B's true tip conflicts.
    _branch_edit(repo, "ddflow/B", "shared.txt", "one\n", "one\nB\n")
    real_tip = PR.tip

    def tip(repo: Path, ref: str, timeout_s: float) -> tuple[str, str]:
        if ref == "ddflow/B":
            return "", "git timed out"
        return real_tip(repo, ref, timeout_s)

    monkeypatch.setattr(PR, "tip", tip)
    out = LC.claim(repo, "B", agent="b", no_worktree=True)
    assert out.exit == 3, "granted on a claimant tip the probe could not resolve"
