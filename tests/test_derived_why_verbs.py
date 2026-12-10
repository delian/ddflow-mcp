"""SC-handoff-note-verbs: the why line covers abandoned, parked and discarded items, and the
interrupted list of `ddflow next --state interrupted` carries each item's why."""

from __future__ import annotations

import json
import subprocess

from conftest import run_cli

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import why_not_running as W

AGENT = "lane-a"


def _init(repo) -> None:
    assert run_cli(repo, "init")[0] == 0
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    assert run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "T1.py")[0] == 0


def _why(repo, item="T1"):
    events = EventLog(repo).read_all()
    return W.derive(fold(events, strict=False), Config.load(repo), events, item, now=4e9)


def test_an_abandoned_item_says_who_gave_it_up_when_and_why(repo):
    _init(repo)
    EventLog(repo, "boss").append(
        "item.abandoned", "T1", {"reason": "superseded by T9", "kind": "task"}
    )
    w = _why(repo)
    assert w["kind"] == "abandoned" and w["by"] == "boss"
    assert "abandoned by boss at 20" in w["line"] and "superseded by T9" in w["line"]
    assert len(w["evidence"]) == 1


def test_a_parked_item_names_the_cause_the_kept_tree_and_the_restore_condition(repo):
    _init(repo)
    EventLog(repo, "sys").append(
        "lane.parked",
        "T1",
        {
            "holder": AGENT,
            "reason": "lease broken for T2",
            "cause": "break",
            "worktree": ".ddflow/worktrees/T1",
            "branch": "ddflow/T1",
            "restore": {"kind": "item", "target": "T2"},
        },
    )
    w = _why(repo)
    assert w["kind"] == "parked" and w["by"] == "sys"
    for part in ("lease broken for T2", "break", ".ddflow/worktrees/T1", "ddflow/T1"):
        assert part in w["line"]
    assert "restores when item T2" in w["line"]  # the restore condition, not the reason's T2


def test_a_discarded_parked_lane_says_who_discarded_and_why(repo):
    _init(repo)
    EventLog(repo, "sys").append(
        "lane.parked", "T1", {"holder": AGENT, "reason": "r", "cause": "expiry"}
    )
    EventLog(repo, "boss").append("lane.discarded", "T1", {"by": "boss", "reason": "work is dead"})
    w = _why(repo)
    assert w["kind"] == "discarded" and "boss" in w["line"] and "work is dead" in w["line"]


def test_a_done_item_still_has_nothing_to_explain(repo):
    _init(repo)
    EventLog(repo).append("item.completed", "T1", {"sha": "s"})
    assert _why(repo) is None


def test_next_state_interrupted_prints_the_why_of_each_row(repo):
    _init(repo)
    code, out, err = run_cli(repo, "--agent", AGENT, "--json", "claim", "T1")
    assert code == 0, out + err
    EventLog(repo, AGENT).append("lease.expired", "T1", {"holder": AGENT, "reason": "silent"})
    code, out, _e = run_cli(repo, "--json", "next", "--state", "interrupted")
    rows = json.loads(out)["items"]
    assert rows and rows[0]["id"] == "T1" and "why" in rows[0]
    code, text, _e = run_cli(repo, "next", "--state", "interrupted")
    assert "why: " in text and AGENT in text
