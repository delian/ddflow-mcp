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
    assert "no commit made on it yet" in said and "abandon" not in said, said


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


def test_a_branch_started_from_another_lanes_merged_commit_is_not_finished(repo, lane):
    """That commit came in by a merge, so it is off main's own line, and nobody made it here."""
    _git(repo, "switch", "-q", "-c", "other")
    commit(repo, {"o.py": "o = 1\n"}, "the other lane's work")
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", "other")
    _git(lane, "merge", "-q", "--ff-only", "other")
    assert BS.merge_back(repo, lane, "main").verdict == "nothing_yet"


@pytest.mark.parametrize("how", ["rebase", "pull --rebase", "cherry-pick"])
def test_work_that_was_rebased_or_picked_and_merged_is_finished(repo, lane, how):
    commit(lane, {"a.py": "a = 1\n"}, "the work")
    work = _git(lane, "rev-parse", "HEAD").strip()
    if how == "rebase":
        _git(lane, "rebase", "-q", "main")
    elif how == "pull --rebase":
        _git(lane, "pull", "-q", "--rebase", str(repo), "main")
    else:
        _git(lane, "reset", "-q", "--hard", "main")
        _git(lane, "cherry-pick", work)
    assert _git(lane, "rev-parse", "HEAD").strip() != work, "it is a commit of another name now"
    _git(repo, "merge", "-q", "--ff-only", "ddflow/T1")
    commit(repo, {"later.py": "z = 1\n"}, "main goes on")
    assert BS.merge_back(repo, lane, "main").verdict == "superseded"


def test_a_branch_moved_back_behind_its_commit_is_not_finished(repo, lane):
    """The commit is in no branch but git's log: "abandon" would lose the last way to it."""
    commit(lane, {"a.py": "a = 1\n"}, "the work")
    _git(lane, "reset", "-q", "--hard", "HEAD~1")
    assert BS.merge_back(repo, lane, "main").verdict == "nothing_yet"


@pytest.mark.parametrize("dropped", ["by the rebase", "by a reset before it"])
def test_a_rebase_that_keeps_nothing_of_the_lane_is_not_finished_work(repo, lane, dropped):
    commit(lane, {"a.py": "a = 1\n"}, "the work")
    if dropped == "by the rebase":
        _git(lane, "rebase", "-q", "--onto", "main", "HEAD")
    else:
        _git(lane, "reset", "-q", "--hard", "HEAD~1")
        _git(lane, "rebase", "-q", "main")
    assert _git(lane, "rev-parse", "HEAD") == _git(repo, "rev-parse", "main")
    commit(repo, {"later.py": "z = 1\n"}, "main goes on")
    assert BS.merge_back(repo, lane, "main").verdict == "nothing_yet"


def test_a_branch_git_keeps_no_log_of_gets_no_verdict(repo, lane):
    _git(lane, "reflog", "expire", "--expire=now", "--all")
    got = BS.merge_back(repo, lane, "main").verdict
    assert got == "unavailable" and "abandon" not in BS.merge_back_note(got)


def test_a_commit_main_does_not_hold_is_neither_unmade_nor_finished(repo, lane):
    commit(lane, {"a.py": "a = 1\n"}, "the work")
    assert BS.merge_back(repo, lane, "main").verdict == "clean"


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


def test_a_generated_file_the_lane_re_recorded_is_still_not_its_own(repo, lane, monkeypatch):
    monkeypatch.setattr(DN, "pin_files", lambda *_a: ["shared.txt"])
    commit(lane, {"a.py": "a = 1\n", "shared.txt": "mine\n"}, "the work and its re-record")
    commit(repo, {"shared.txt": "theirs\n"}, "main re-records")
    said = DN.line(repo, lane, "test", item_globs=["a.py"], once=False)
    assert "none of your files; 1 re-records generated files" in said, said
