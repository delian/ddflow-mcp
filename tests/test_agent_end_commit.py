"""A finished agent commits its own event shard and leaves nothing dirty, unnamed (DX-agent-end-commit).

A finished or parked agent used to leave its `.ddflow/events/<agent>.jsonl` and its config
edits uncommitted in the primary checkout. `session end` commits the shards (the stop door),
and names any other dirty file with the exact command; `doctor` names the shards by owner and
age. The fixture agent below stops mid-way and both its shard and its dirty file are accounted.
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


def test_a_fixture_agent_that_stops_mid_way_commits_its_shard_and_names_its_dirty_file(repo):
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
    note = out.data.get("dirty_files", "")
    assert ".ddflow/config.toml" in note, note  # the exact file, by name
    # The scoped command is asserted IN FULL: the literal pathspec follows `git commit -m 'WIP' --`.
    assert "git add -- ':(literal).ddflow/config.toml'" in note, note
    assert "git commit -m 'WIP' -- ':(literal).ddflow/config.toml'" in note, note
    assert _git(repo, "diff", "--cached", "--name-only") == "", "left staging clean"


def test_dirty_other_does_not_count_the_event_shards(repo):
    from ddflow.services import eventcommit as EC

    agent = _fixture_agent(repo)
    other = EC.dirty_other(repo)
    assert other == [".ddflow/config.toml"], other
    assert not any(p.startswith(".ddflow/events/") for p in other)


def test_dirty_files_note_is_empty_when_the_working_tree_only_held_the_shards(repo):
    from ddflow.services import eventcommit as EC

    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt", "--no-verify")
    K.session_end(repo, "s1")
    assert EC.dirty_files_note(repo) == ""
