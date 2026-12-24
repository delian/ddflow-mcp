"""Bb63b008bba, the backstop: a branch landed by raw git is asked for its pins at `complete`.

`ddflow merge` judges before it lands and is the control (test_pins_approval_guard); these are the
plain hand landings the completion still finds."""

# ruff: noqa: F811  (fixtures imported from pins_guard_support)
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git
from pins_guard_support import (  # noqa: F401
    GEN,
    LINES,
    RECIPES,
    _a_person,
    _approved,
    _blockers,
    _bypass,
    _code,
    _commit,
    _events,
    _fast_forward,
    _main_moves,
    _merge,
    _regenerate,
    proj,
    tree,
)

from ddflow.config import Config
from ddflow.infra.log import EventLog


def test_a_branch_landed_by_hand_is_refused_at_complete_and_by_a_late_merge(proj, tree):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    git(proj, "merge", "-q", "--no-ff", "--no-edit", git(tree, "rev-parse", "--abbrev-ref", "HEAD"))
    said = _blockers(proj)
    assert "snap.txt" in said, said
    assert "ddflow pins regenerate --only golden-snapshots --approval request" in said, said
    late = _merge(proj)  # recording that landing now is refused for the same reason
    assert late.exit == 3 and "snap.txt" in late.reason, late.reason
    _approved(proj, tree)  # and the approved route, in the item's tree, settles both
    assert "snap.txt" not in _blockers(proj)
    late = _merge(proj)
    assert late.exit == 0, late.reason


def test_a_branch_fast_forwarded_by_hand_is_refused_at_complete(proj, tree):
    _main_moves(proj)
    git(tree, "merge", "-q", "--ff-only", "main")  # what main wrote is not the item's
    _code(tree, ["changed on main", *LINES[1:], "new"])
    _bypass(tree)
    _commit(tree, "work")
    said = _fast_forward(proj, tree)
    assert "snap.txt" in said and "--approval request" in said, said
    _approved(proj, tree)
    assert "snap.txt" not in _fast_forward(proj, tree)


@pytest.mark.parametrize("how", ["rebase", "cherry-pick"])
def test_a_fast_forward_of_replayed_commits_is_refused_too(proj, tree, how):
    """The reflog names a rebase once, and a cherry-pick by its own word, not as `commit`."""
    for line in ("one", "two"):  # the pin changes in the first commit only
        _code(tree, [*LINES, line])
        if line == "one":
            _bypass(tree)
        _commit(tree, line)
    made = git(tree, "rev-list", "--reverse", "main..HEAD").split()
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    if how == "rebase":
        git(tree, "rebase", "-q", "main")
    else:
        git(tree, "reset", "-q", "--hard", "main")
        git(tree, "cherry-pick", *made)
    assert "snap.txt" in _fast_forward(proj, tree)


@pytest.mark.parametrize("how", [("merge", "-q", "--ff-only"), ("reset", "-q", "--hard")])
def test_commits_another_branch_made_count_when_landed_by_hand(proj, tree, how):
    """B400d32c560: the item branch's own reflog does not name them; the base's says what it was."""
    side = proj.parent / "side"
    git(proj, "worktree", "add", "-q", "-b", "side", str(side))
    _code(side, [*LINES, "new"])
    _bypass(side)
    _commit(side, "bypassed on the side")
    git(tree, *how, "side")
    assert "snap.txt" in _fast_forward(proj, tree)


def test_a_branch_squashed_by_hand_and_deleted_is_not_passed(proj, tree):
    """No gate need have seen its last commit: nothing left here says what landed."""
    (tree / "other.txt").write_text("x\n")
    _commit(tree, "clean")
    code, out, err = run_cli(
        tree, "gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "ran it",
        agent="bot",
    )  # fmt: skip
    assert code == 0, out + err
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    branch = git(tree, "rev-parse", "--abbrev-ref", "HEAD")
    git(proj, "merge", "-q", "--squash", branch)
    git(proj, "commit", "-qm", "squashed")
    git(tree, "checkout", "-q", "--detach")
    git(proj, "branch", "-q", "-D", branch)
    assert "could not verify" in _blockers(proj)


def test_a_pin_squashed_onto_main_by_hand_is_refused_by_the_merge_too(proj, tree):
    """main holds the new content already; the branch did not take it from there."""
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    git(proj, "merge", "-q", "--squash", git(tree, "rev-parse", "HEAD"))
    git(proj, "commit", "-qm", "squashed")
    assert "snap.txt" in _blockers(proj)
    out = _merge(proj)
    assert out.exit == 3 and "snap.txt" in out.reason, out.reason


def test_a_pin_the_hand_merge_itself_wrote_is_judged(proj, tree):
    (tree / "other.txt").write_text("x\n")
    _commit(tree, "work")
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    git(proj, "merge", "-q", "--no-ff", "--no-commit", git(tree, "rev-parse", "HEAD"))
    (proj / "snap.txt").write_text("written in the merge\n")
    _commit(proj, "merge it")
    assert "snap.txt" in _blockers(proj)


@pytest.mark.parametrize("how", ["sha", "twice", "through a side"])
def test_a_fast_forward_is_found_whatever_its_words(proj, tree, how):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    git(proj, "merge", "-q", "--ff-only", git(tree, "rev-parse", "HEAD"))
    if how == "twice":
        (tree / "other.txt").write_text("x\n")
        _commit(tree, "more")
        git(proj, "merge", "-q", "--ff-only", git(tree, "rev-parse", "HEAD"))
    if how == "through a side":  # the base left the tip for a commit with the same pin, and back
        tip = git(tree, "rev-parse", "HEAD")
        side = git(proj, "commit-tree", f"{tip}^{{tree}}", "-p", f"{tip}~1", "-m", "the same pin")
        for sha in (side, tip):  # the ref alone: the working tree holds the event log
            git(proj, "update-ref", "-m", f"reset: moving to {sha}", "refs/heads/main", sha)
    assert "snap.txt" in _blockers(proj)


def test_a_hand_landing_nothing_can_date_is_not_passed(proj, tree):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    git(proj, "merge", "-q", "--ff-only", git(tree, "rev-parse", "--abbrev-ref", "HEAD"))
    git(proj, "reflog", "expire", "--expire=now", "--all")
    assert "could not verify" in _blockers(proj)


def test_a_branch_with_nothing_of_its_own_is_not_blamed_for_mains_pins(proj, tree):
    _main_moves(proj)
    git(tree, "merge", "-q", "--ff-only", "main")
    assert "snap.txt" not in _fast_forward(proj, tree)


def test_a_request_the_forge_squashed_is_judged_at_complete(proj, tree):
    """Its branch never becomes an ancestor of main, and main holds the pin's new blob."""
    from types import SimpleNamespace

    from ddflow.api.lifecycle import merge_pins as MP

    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    branch = git(tree, "rev-parse", "--abbrev-ref", "HEAD")
    git(proj, "merge", "-q", "--squash", branch)
    git(proj, "commit", "-qm", "squashed on the forge")
    head = git(tree, "rev-parse", "HEAD")

    def judged(name: str, sha: str) -> SimpleNamespace:
        it = SimpleNamespace(
            kind="task", branch=name, merged_sha="", promote_to="", base="main",
            pr=SimpleNamespace(state="merged", head_sha=sha), gates={},
        )  # fmt: skip
        v = SimpleNamespace(blockers=[], warnings=[])
        MP.landed_unapproved(proj, Config.load(proj), EventLog(proj, "bot"), it, v, [])
        return v

    for name in (branch, "deleted-after-the-merge"):
        v = judged(name, head)
        assert len(v.blockers) == 1 and "snap.txt" in v.blockers[0]
    git(tree, "reset", "-q", "--hard", "main~1")  # the branch moved on: the merged head counts
    assert "snap.txt" in judged(branch, head).blockers[0]
    for name, sha in (("deleted-after-the-merge", "0" * 40), (branch, "0" * 40), (branch, "")):
        missing = judged(name, sha)
        assert "could not verify" in missing.blockers[0]
        assert ("git fetch" if sha else "ddflow pr sync") in missing.blockers[0]


def test_a_branch_landed_by_hand_and_deleted_is_judged_by_its_last_gated_commit(proj, tree):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    code, out, err = run_cli(
        tree, "gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "ran it",
        agent="bot",
    )  # fmt: skip
    assert code == 0, out + err
    branch = git(tree, "rev-parse", "--abbrev-ref", "HEAD")
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    git(proj, "merge", "-q", "--no-ff", "--no-edit", branch)
    git(tree, "checkout", "-q", "--detach")
    git(proj, "branch", "-q", "-D", branch)
    assert "snap.txt" in _blockers(proj)


@pytest.mark.parametrize("branch_is", ["deleted", "moved back"])
def test_a_commit_made_after_the_last_gate_is_judged_too(proj, tree, branch_is):
    (tree / "other.txt").write_text("clean\n")
    _commit(tree, "clean")
    code, out, err = run_cli(
        tree, "gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "ran it",
        agent="bot",
    )  # fmt: skip
    assert code == 0, out + err
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "after the gate")
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    branch = git(tree, "rev-parse", "--abbrev-ref", "HEAD")
    git(proj, "merge", "-q", "--no-ff", "--no-edit", branch)
    if branch_is == "deleted":
        git(tree, "checkout", "-q", "--detach")
        git(proj, "branch", "-q", "-D", branch)
    else:
        git(tree, "reset", "-q", "--hard", "HEAD~1")
    assert "snap.txt" in _blockers(proj)


@pytest.mark.parametrize("how", ["restored", "approved"])
def test_a_pin_put_right_after_the_last_gate_is_not_held_against_the_landing(proj, tree, how):
    """What the merge commit landed is judged, not what the gated commit held on the way."""
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "bypassed")
    code, out, err = run_cli(
        tree, "gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "ran it",
        agent="bot",
    )  # fmt: skip
    assert code == 0, out + err
    if how == "restored":
        _code(tree, LINES)
        _bypass(tree)
        _commit(tree, "put back")
    else:
        _approved(proj, tree)
        (tree / "other.txt").write_text("x\n")
        _commit(tree, "more")
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    git(proj, "merge", "-q", "--no-ff", "--no-edit", git(tree, "rev-parse", "HEAD"))
    assert "snap.txt" not in _blockers(proj)


def test_a_branch_moved_back_after_its_landing_is_not_believed(proj, tree):
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "work")
    code, out, err = run_cli(
        tree, "gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "ran it",
        agent="bot",
    )  # fmt: skip
    assert code == 0, out + err
    (proj / "elsewhere.txt").write_text("main moves\n")
    _commit(proj, "main moves")
    git(proj, "merge", "-q", "--no-ff", "--no-edit", git(tree, "rev-parse", "HEAD"))
    git(tree, "reset", "-q", "--hard", "main~1")
    assert "snap.txt" in _blockers(proj)


def test_a_commit_message_does_not_pass_for_a_sync(proj, tree, monkeypatch):
    monkeypatch.setenv("GIT_COMMITTER_DATE", "1797000000 +0000")  # one second for both reflogs
    _code(tree, [*LINES, "new"])
    _bypass(tree)
    _commit(tree, "re-record main: golden")
    assert "snap.txt" in _fast_forward(proj, tree)


def test_a_merge_named_fast_forward_is_still_the_branchs_own(proj, tree):
    """git's reflog says how a merge was made, whatever its message says."""
    git(tree, "branch", "-q", "side")
    (tree / "other.txt").write_text("x\n")
    _commit(tree, "work")
    git(proj, "worktree", "add", "-q", str(proj.parent / "side"), "side")
    side = proj.parent / "side"
    _code(side, [*LINES, "new"])
    _bypass(side)
    _commit(side, "bypassed on the side")
    git(tree, "merge", "-q", "--no-ff", "-m", "Fast-forward", "side")
    assert "snap.txt" in _fast_forward(proj, tree)
