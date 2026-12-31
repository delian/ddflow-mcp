"""A finished agent commits its own event shard and leaves nothing dirty, unnamed (DX-agent-end-commit).

A finished or parked agent used to leave its `.ddflow/events/<agent>.jsonl` and its config
edits uncommitted in the primary checkout. `session end` commits the shards (the stop door),
and names a dirty file of the lane's own items with the exact command; `doctor` names the shards by owner and
age. The fixture agent below stops mid-way.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

from ddflow.api import knowledge as K


def _fixture_agent(repo: Path) -> str:
    """A fixture agent that stops mid-way: it appends one event to its own shard and edits a
    tracked config file in the primary checkout, then never merges anything."""
    from ddflow.infra.log import EventLog

    agent = "agent-test-ab12cd"
    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt", "--no-verify")
    EventLog(repo, agent).append("task.added", "T1", {"title": "t", "globs": []})
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text() + "# the fixture agent's uncommitted edit\n")
    return agent


def test_shard_owner_is_the_shards_agent_id():
    from ddflow.services import eventcommit as EC

    assert EC.shard_owner(".ddflow/events/impl-ra-ab12cd.jsonl") == "impl-ra-ab12cd"


def test_uncommitted_shards_named_reports_owner_and_age(repo):
    from ddflow.services import eventcommit as EC

    agent = _fixture_agent(repo)
    named = EC.uncommitted_shards_named(repo)
    assert named, "the fixture agent's shard is uncommitted"
    row = named[0]
    assert row["owner"] == agent, row  # `agent-test-ab12cd` keeps its name as the shard stem
    assert row["shard"] == f".ddflow/events/{agent}.jsonl", row
    assert isinstance(row["age_s"], int) and row["age_s"] >= 0, row


def test_a_fixture_agent_that_stops_mid_way_commits_its_shard(repo):
    from ddflow.services import eventcommit as EC

    agent = _fixture_agent(repo)
    before = EC.uncommitted_shards(repo)
    assert before, "premise: the fixture agent's shard is uncommitted before it stops"

    out = K.session_end(repo, "s1", agent=agent)

    assert out.data.get("events_committed"), out.data
    assert EC.uncommitted_shards(repo) == [], "the agent's shard is committed at the stop door"
    # The commit names the session.ended event this very stop wrote: `S.end` appends it
    # BEFORE `end_of_run` commits (end_of_run is evaluated after S.end), so the stop's own
    # event is not left uncommitted (critic/rubber_duck #1, twice refuted).
    shard = f".ddflow/events/{agent}.jsonl"
    assert '"session.ended"' in _git(repo, "show", f"HEAD:{shard}"), "its stop event is committed"
    assert _git(repo, "diff", "--cached", "--name-only") == "", "left staging clean"


def _worked_on(repo: Path, item: str, glob: str, agent: str = "lane-a") -> None:
    """``agent`` claimed ``item``, which writes ``glob``, and let it go again."""
    assert run_cli(repo, "task", "add", item, "--title", item, "--globs", glob)[0] == 0
    assert run_cli(repo, "claim", item, "--no-worktree", agent=agent)[0] == 0
    assert run_cli(repo, "release", item, agent=agent)[0] == 0


def _dirty(repo: Path, *paths: str) -> None:
    for rel in paths:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("changed\n")


def test_session_end_names_the_dirty_files_of_the_lanes_own_item_and_no_other(repo):
    """Trial 6: a lane was told to commit 37 files of others as WIP (B5ae145774c)."""
    _fixture_agent(repo)
    assert run_cli(repo, "session", "start", agent="lane-a")[0] == 0
    _worked_on(repo, "T2", "src/**")
    _worked_on(repo, "T3", "other.py", agent="lane-b")
    _dirty(repo, "src/a.py", "AGENTS.md", "other.py", "perf.data")
    note = K.session_end(repo, agent="lane-a").data.get("dirty_files", "")
    assert "git add -- ':(literal)src/a.py' && git commit" in note, note
    assert "git commit -m 'WIP' -- ':(literal)src/a.py'`" in note, note
    assert "1 uncommitted file(s)" in note
    for foreign in ("AGENTS.md", "other.py", "perf.data", "config.toml"):
        assert foreign not in note
    assert _git(repo, "diff", "--cached", "--name-only") == "", "it only says so"


def test_a_lane_without_dirty_files_of_its_own_hears_nothing_of_others(repo):
    _fixture_agent(repo)
    _worked_on(repo, "T2", "src/**")
    _dirty(repo, "AGENTS.md", "perf.data")
    assert "dirty_files" not in K.session_end(repo, agent="lane-a").data
    assert "dirty_files" not in K.session_end(repo, "s2", agent="never-had-an-item").data


def test_an_item_of_an_earlier_session_is_not_the_lanes_own_any_more(repo):
    """A long-lived name has many items behind it; whoever works there now owns the files."""
    _fixture_agent(repo)
    assert run_cli(repo, "session", "start", agent="lane-a")[0] == 0
    _worked_on(repo, "T2", "old.py")
    assert K.session_end(repo, agent="lane-a").exit == 0
    assert run_cli(repo, "session", "start", agent="lane-a")[0] == 0
    _worked_on(repo, "T3", "new.py")
    _dirty(repo, "old.py", "new.py")
    note = K.session_end(repo, agent="lane-a").data.get("dirty_files", "")
    assert "new.py" in note and "old.py" not in note


def test_dirty_other_does_not_count_the_event_shards(repo):
    from ddflow.services import eventcommit as EC

    _fixture_agent(repo)
    other = EC.dirty_other(repo)
    assert other == [".ddflow/config.toml"], other
    assert not any(p.startswith(".ddflow/events/") for p in other)


def test_dirty_files_note_is_empty_when_the_working_tree_only_held_the_shards(repo):
    from ddflow.services import eventcommit as EC

    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt", "--no-verify")
    K.session_end(repo, "s1")
    assert EC.dirty_files_note(repo, ["**"]) == ""
