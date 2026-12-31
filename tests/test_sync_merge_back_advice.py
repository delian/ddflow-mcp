"""B-sync-says-abandon-live-work: `ddflow sync --check` told a lane to abandon the item it had just
claimed. Its branch had no commit yet, so main "held its work already"; the test it had written was
in no commit. Beside it the brief counted shared generated files as the lane's own."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import commit
from helpers import git as _git

from ddflow.services import branchsync as BS
from ddflow.services import drift as D
from ddflow.services import drift_notice as DN


@pytest.fixture
def lane(repo):
    """T1, claimed on a.py; main has gone on by one commit of code since."""
    installed_project(repo)
    run_cli(repo, "task", "add", "T1", "--title", "a", "--globs", "a.py")
    code, out, err = run_cli(repo, "--json", "claim", "T1", agent="bot")
    assert code == 0, out + err
    commit(repo, {"other.py": "x = 1\n"}, "main goes on")
    return Path(json.loads(out)["worktree"])


def _check(repo) -> str:
    code, out, err = run_cli(repo, "sync", "T1", "--check", agent="bot")
    assert code == 0, out + err
    return out


def test_a_claimed_item_with_an_uncommitted_test_is_never_abandoned(repo, lane):
    (lane / "test_a.py").write_text("def test_a():\n    assert False\n")
    said = _check(repo)
    assert "merge-back uncommitted" in said and "commit it first" in said, said
    assert "superseded" not in said and "already in the base" not in said, said
    assert (lane / "test_a.py").exists()


def test_a_branch_nobody_committed_on_is_not_finished_work(repo, lane):
    said = _check(repo)
    assert "nothing is committed on it yet" in said and "abandon" not in said, said


@pytest.mark.parametrize("how", ["--no-ff", "--ff-only"])
@pytest.mark.parametrize("dirty", [False, True])
def test_work_that_was_merged_is_superseded_unless_something_is_left(repo, lane, dirty, how):
    if how == "--ff-only":
        _git(lane, "merge", "-q", "main")  # the branch must hold the base to land so
    commit(lane, {"a.py": "a = 1\n"}, "the work")
    branch = _git(lane, "branch", "--show-current") or "ddflow/T1"
    _git(repo, "merge", "-q", how, "--no-edit", str(branch).strip())
    commit(repo, {"later.py": "z = 1\n"}, "main goes on")
    if dirty:
        (lane / "a.py").write_text("a = 2\n")
    got = BS.merge_back(repo, lane, "main").verdict
    assert got == ("uncommitted" if dirty else "superseded")
    note = BS.merge_back_note(got)
    assert ("never abandon it" in note) if dirty else ("if nobody works on it" in note)


def test_a_tree_that_cannot_be_read_is_not_called_clean(repo, lane, monkeypatch):
    monkeypatch.setattr(BS.W, "dirty", lambda *_a, **_k: [f"{BS.W.UNREADABLE}no git"])
    assert BS.merge_back(repo, lane, "main").verdict == "uncommitted"


def test_no_verdict_advises_to_abandon_without_a_condition():
    for verdict in ("up_to_date", "nothing_yet", "clean", "conflicts:2", "unavailable", ""):
        assert "abandon" not in BS.merge_back_note(verdict)


# -- what the brief counts as yours ------------------------------------------------------------


def _report(*commits: tuple[str, ...]) -> D.DriftReport:
    made = tuple(D.Commit(f"{n:040x}", "s", paths) for n, paths in enumerate(commits))
    return D.DriftReport("main", len(made), 0, made, made, code_behind=len(made))


def _said(report, *mine: str) -> str:
    return DN.text_of(report, mine, notify="relevant", relevant_commits=1)


def test_a_generated_file_every_item_shares_is_not_yours():
    pins = _report(("tests/golden/x.ambr",), ("README.md",))
    said = _said(pins, "a.py")
    assert "none of your files" in said and "2 re-record generated files" in said, said
    assert "touch your files" not in said


def test_your_files_are_counted_by_the_commits_that_touch_them():
    said = _said(_report(("a.py", "README.md"), ("README.md",), ("b/c.py",)), "a.py", "b/**")
    assert "2 touch your files (a.py, b/c.py)" in said, said
