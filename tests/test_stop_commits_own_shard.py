"""`ddflow stop` commits the caller's own event log also when it holds nothing
(B-stop-holding-nothing-leaves-own-shard).

An agent that only files records (a planner, a researcher) never holds an item, so `stop` answered
"holds nothing" before it reached the commit that `[log].commit_events_at` names stop for, and its
records stayed uncommitted in the primary checkout.
"""

from __future__ import annotations

import pytest
from conftest import run_cli
from helpers import git as _git
from test_stop_same_name_session import REVIEWER, as_session, tree  # noqa: F401 -- `tree` is a fixture

from ddflow.api.lifecycle import leaving as P
from ddflow.services import eventcommit as EC

PLANNER = "planner"


def _shard(agent: str) -> str:
    return f".ddflow/events/{agent}.jsonl"


@pytest.fixture
def filed(repo):
    """Two agents that hold nothing; each filed one record."""
    assert run_cli(repo, "init")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    for agent in (PLANNER, "other"):
        code, out, err = run_cli(repo, "memory", "add", f"{agent} knows a fact", agent=agent)
        assert code == 0, out + err
    assert {_shard(PLANNER), _shard("other")} <= set(EC.uncommitted_shards(repo))
    return repo


def test_stop_that_holds_nothing_commits_its_own_records_and_no_other_agents(filed):
    code, out, err = run_cli(filed, "stop", agent=PLANNER)

    assert code == 2, out + err  # still: there was nothing to leave
    assert "holds nothing" in out and "event log committed" in out, out
    left = EC.uncommitted_shards(filed)
    assert _shard(PLANNER) not in left and _shard("other") in left
    assert _git(filed, "log", "-1", "--format=%s") == "events: stop"


def test_a_second_stop_has_nothing_to_commit_and_says_nothing_about_it(filed):
    run_cli(filed, "stop", agent=PLANNER)
    head = _git(filed, "rev-parse", "HEAD")
    code, out, _err = run_cli(filed, "stop", agent=PLANNER)
    assert code == 2 and "holds nothing" in out and "event log" not in out, out
    assert _git(filed, "rev-parse", "HEAD") == head


def test_the_answer_as_data_names_the_commit(filed):
    out = P.stop(filed, agent=PLANNER)
    assert out.exit == 2 and out.data["actions"] == []
    assert _git(filed, "rev-parse", "HEAD").startswith(out.data["events_committed"])


def test_a_commit_that_is_refused_is_said_and_changes_no_exit_code(filed, monkeypatch):
    monkeypatch.setattr(EC, "commit_shards", lambda *a, **k: ("", "a merge is in progress"))
    out = P.stop(filed, agent=PLANNER)
    assert out.exit == 2 and "a merge is in progress" in out.reason


@pytest.mark.parametrize(
    "setting", [("log.commit_events_at", "merge"), ("log.commit_events", "false")]
)
def test_a_project_that_leaves_the_stop_door_out_gets_no_commit(filed, setting):
    assert run_cli(filed, "config", *setting)[0] == 0
    out = P.stop(filed, agent=PLANNER)
    assert out.exit == 2 and _shard(PLANNER) in EC.uncommitted_shards(filed)


def test_a_caller_that_only_wears_the_holders_name_commits_nothing(repo, tree, monkeypatch):  # noqa: F811
    """A reviewer in the item's tree has the holder's name, not its records."""
    as_session(monkeypatch, REVIEWER)
    head = _git(repo, "rev-parse", "HEAD")
    out = P.stop(repo, agent="", called_from=tree)
    assert out.exit == 2 and "holder-session" in out.reason
    assert _git(repo, "rev-parse", "HEAD") == head and "events_committed" not in out.data
