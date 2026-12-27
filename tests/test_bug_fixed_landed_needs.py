"""`bug fixed --landed` ends the bug's fix task also when another item needs it (B0f1501fd09).

The fix landed with some other item, so the task has nothing left to do; kept for the item that needs
it, it was offered as work for ever and its dependent waited for ever. The operator (Q23aee86904):
remove the task and let the dependent need the item that landed the fix."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from test_bug_fixed_landed import _item, _landed_elsewhere
from test_bug_regression_verified import FAILS_FIRST, _commit

from ddflow import api
from ddflow.api.knowledge import bug_close as BC
from ddflow.api.knowledge import bug_landed as BL
from ddflow.infra.log import EventLog

TEST = "tests/test_f.py::test_f"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _task(repo, tid: str, *needs: str, parent: str = "") -> None:
    data = {"title": f"the {tid} work", "globs": [f"{tid}.py"], "needs": list(needs)}
    EventLog(repo, "planner").append(
        "task.added", tid, data | ({"parent": parent} if parent else {})
    )


def _landed_by(repo: Path, item: str, sha: str, *, before: str | None = "") -> None:
    """The log says that ``item`` landed as ``sha`` on a base that was at ``before`` (None: it does
    not say, as for a merged pull request), and is done."""
    log = EventLog(repo, "lander")
    data = {"sha": sha}
    if before is not None:
        data |= {
            "landed_before": before or _git(repo, "rev-parse", f"{sha}^1"),
            "landed_after": sha,
        }
    log.append("worktree.merged", item, data)
    log.append("item.completed", item, {"sha": sha})


@pytest.fixture
def stuck(repo):
    """B1 is fixed on main by LANDER's commit; WAITER needs fix-B1. The commit."""
    sha = _landed_elsewhere(repo)
    _task(repo, "LANDER")
    _landed_by(repo, "LANDER", sha)
    _task(repo, "WAITER", "fix-B1")
    return sha


def _close(repo, sha):
    res = api.bug_fixed(repo, "B1", regression_test=TEST, landed=sha)
    assert res.exit == 0, res.reason
    return res


def test_the_task_goes_and_its_dependent_needs_the_item_that_landed_the_fix(repo, stuck):
    res = _close(repo, stuck)
    assert res.data["fix_task_removed"] == "fix-B1", res.data
    assert _item(repo, "fix-B1").removed
    assert _item(repo, "WAITER").needs == ["LANDER"]
    [change] = [e for e in EventLog(repo).read_all() if e.kind == "task.updated"]
    assert "fix-B1" in change.data["reason"] and "B1" in change.data["reason"], change.data


def _ready(repo) -> list[str]:
    _code, out, _err = run_cli(repo, "--json", "next")
    return [r["id"] for r in json.loads(out)["ready"]]


def test_the_dependent_may_start_then(repo, stuck):
    assert "WAITER" not in _ready(repo)
    _close(repo, stuck)
    assert "WAITER" in _ready(repo)


def test_the_command_says_who_needs_what_now(repo, stuck):
    code, out, err = run_cli(
        repo, "bug", "fixed", "B1", "--regression-test", TEST, "--landed", stuck
    )
    assert code == 0, err
    assert "fix task fix-B1 removed" in out and "WAITER" in out and "LANDER" in out, out


def test_other_needs_stay_and_none_is_named_twice(repo, stuck):
    _task(repo, "OTHER")
    _task(repo, "BOTH", "OTHER", "fix-B1", "LANDER")
    _close(repo, stuck)
    assert _item(repo, "BOTH").needs == ["OTHER", "LANDER"]


def _inner_commit_of_a_merge(repo: Path) -> str:
    """The fix is one commit of a branch that is merged; HEAD is the merge."""
    installed_project(repo)
    (repo / "src.py").write_text("def f():\n    return 1\n")
    run_cli(repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest -q")
    _commit(repo, "src")
    run_cli(repo, "bug", "found", "--id", "B1", "--summary", "f returns 1")
    _git(repo, "checkout", "-qb", "topic")
    (repo / "src.py").write_text("def f():\n    return 2\n")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_f.py").write_text(FAILS_FIRST)
    _git(repo, "add", "src.py", "tests")
    _git(repo, "commit", "-qm", "the fix", "--no-verify")
    inner = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "--no-verify", "-m", "merge LANDER", "topic")
    return inner


@pytest.mark.parametrize("before", ["", None])
def test_a_commit_inside_the_items_merge_names_the_item(repo, before):
    """What the log holds is the merge; a merged pull request's record does not say what was before."""
    inner = _inner_commit_of_a_merge(repo)
    _task(repo, "LANDER")
    _landed_by(repo, "LANDER", _git(repo, "rev-parse", "HEAD"), before=before)
    _task(repo, "WAITER", "fix-B1")
    _close(repo, inner)
    assert _item(repo, "WAITER").needs == ["LANDER"]


def test_a_lint_bug_that_needs_no_test_hands_its_task_over_too(repo):
    inner = _inner_commit_of_a_merge(repo)
    lint = "Bci-ruff-format-1"
    told = "merge CI check failed: ruff format --check (CI: Lint)"
    code, out, err = run_cli(
        repo, "bug", "found", "--id", lint, "--summary", "red", "--title", told, "--new"
    )
    assert code == 0, out + err
    _task(repo, "LANDER")
    _landed_by(repo, "LANDER", _git(repo, "rev-parse", "HEAD"))
    _task(repo, "WAITER", f"fix-{lint}")
    res = api.bug_fixed(repo, lint, lint_exempt="ruff format is green", landed=inner)
    assert res.exit == 0, res.reason
    assert _item(repo, "WAITER").needs == ["LANDER"]


def test_a_merge_of_no_known_item_is_not_the_next_items(repo):
    inner = _inner_commit_of_a_merge(repo)
    (repo / "later.txt").write_text("x\n")
    _commit(repo, "NEXT lands")
    _task(repo, "NEXT")
    _landed_by(repo, "NEXT", _git(repo, "rev-parse", "HEAD"))
    _task(repo, "WAITER", "fix-B1")
    assert _close(repo, inner).data["fix_task_kept"] == "needed"


def test_nothing_is_closed_when_git_cannot_say_how_the_fix_came_in(repo, stuck, monkeypatch):
    real = BL.W.git

    def broken(where, *args, **kw):
        if args[0] == "rev-list" and "--ancestry-path" in args:
            return real(where, "rev-list", "--no-such-option")
        return real(where, *args, **kw)

    monkeypatch.setattr(BL.W, "git", broken)
    with pytest.raises(BL.W.GitError, match="how"):
        api.bug_fixed(repo, "B1", regression_test=TEST, landed=stuck)
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]


def test_a_commit_of_a_fast_forwarded_branch_names_the_item(repo):
    """[merge] ff-only: the branch's commits are the base's own, and the last one is the landing."""
    sha = _landed_elsewhere(repo)
    head = _git(repo, "rev-parse", "HEAD")
    _task(repo, "LANDER")
    _landed_by(repo, "LANDER", head, before=_git(repo, "rev-parse", f"{sha}^1"))
    _task(repo, "WAITER", "fix-B1")
    _close(repo, sha)
    assert _item(repo, "WAITER").needs == ["LANDER"]


def test_a_landing_that_is_recorded_while_the_bug_closes_is_seen(repo, monkeypatch):
    """The item is looked up in the log as it is under the lock, not as it was at the start."""
    sha = _landed_elsewhere(repo)
    _task(repo, "LANDER")
    _task(repo, "WAITER", "fix-B1")
    real = BC._way_in

    def meanwhile(*args):
        got = real(*args)
        _landed_by(repo, "LANDER", sha)
        return got

    monkeypatch.setattr(BC, "_way_in", meanwhile)
    _close(repo, sha)
    assert _item(repo, "WAITER").needs == ["LANDER"]


def test_a_later_commit_on_the_base_is_not_the_next_items(repo):
    """What was committed straight on the base came with no merge, though one follows."""
    sha = _landed_elsewhere(repo)
    _task(repo, "NEXT")
    _landed_by(repo, "NEXT", _git(repo, "rev-parse", "HEAD"))
    _task(repo, "WAITER", "fix-B1")
    assert _close(repo, sha).data["fix_task_kept"] == "needed"


def test_an_ended_item_needs_the_lander_too_and_may_be_reopened(repo, stuck):
    _task(repo, "ENDED", "fix-B1")
    EventLog(repo, "planner").append("item.abandoned", "ENDED", {"reason": "not now"})
    _close(repo, stuck)
    assert _item(repo, "ENDED").needs == ["LANDER"]
    EventLog(repo, "planner").append("item.reopened", "ENDED", {"reason": "now"})
    assert "ENDED" in _ready(repo)


@pytest.mark.parametrize("ledger", [False, True])
def test_the_needs_move_and_the_task_ends_in_one_write_or_not_at_all(
    repo, stuck, monkeypatch, ledger
):
    if ledger:
        run_cli(repo, "config", "--set", "lanes.chain_ledger", "true")
    _task(repo, "SECOND", "fix-B1")
    real, sizes = EventLog.append_many, []

    def full_disk(self, items):
        rows = list(items)
        sizes.append([r[0] for r in rows])
        raise OSError(28, "no space left")

    monkeypatch.setattr(EventLog, "append_many", full_disk)
    with pytest.raises(OSError, match="no space"):
        _close(repo, stuck)
    assert sizes[0].count("task.updated") == 2 and "task.removed" in sizes[0]
    monkeypatch.setattr(EventLog, "append_many", real)
    assert _item(repo, "WAITER").needs == _item(repo, "SECOND").needs == ["fix-B1"]


def test_a_fix_that_no_item_landed_keeps_the_task(repo):
    """Nothing to point the dependent at: as before, and said."""
    sha = _landed_elsewhere(repo)
    _task(repo, "WAITER", "fix-B1")
    res = _close(repo, sha)
    assert res.data["fix_task_kept"] == "needed"
    assert _item(repo, "WAITER").needs == ["fix-B1"] and not _item(repo, "fix-B1").removed


def test_a_task_with_open_work_below_it_is_kept(repo, stuck):
    _task(repo, "CHILD", parent="fix-B1")
    res = _close(repo, stuck)
    assert res.data["fix_task_kept"] == "needed"
    assert _item(repo, "WAITER").needs == ["fix-B1"], "all or nothing"


def test_a_need_that_would_close_a_circle_is_not_made(repo):
    """The lander has merged but is not completed, and itself needs the dependent."""
    sha = _landed_elsewhere(repo)
    _task(repo, "WAITER", "fix-B1")
    _task(repo, "LANDER", "WAITER")
    EventLog(repo, "lander").append(
        "worktree.merged", "LANDER", {"sha": sha, "landed_before": "x", "landed_after": sha}
    )
    res = _close(repo, sha)
    assert res.data["fix_task_kept"] == "needed"
    assert _item(repo, "WAITER").needs == ["fix-B1"]
