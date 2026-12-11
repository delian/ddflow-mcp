"""SC-derived-why: one derived reason line for every item that is not running."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from conftest import run_cli

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import why_not_running as W

AGENT = "lane-a"


def _git(tree, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _init(repo) -> None:
    assert run_cli(repo, "init")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")


def _task(repo, item="T1", needs="") -> None:
    args = ["task", "add", item, "--title", item, "--globs", f"{item}.py"]
    assert run_cli(repo, *args, *(["--needs", needs] if needs else []))[0] == 0


def _claim(repo, item="T1") -> Path:
    code, out, err = run_cli(repo, "--agent", AGENT, "--json", "claim", item)
    assert code == 0, out + err
    return Path(json.loads(out)["worktree"])


def _why(repo, item="T1", at=None) -> dict:
    events = EventLog(repo).read_all()
    st = fold(events, strict=False)
    now = at if at is not None else 4_000_000_000.0
    return W.derive(st, Config.load(repo), events, item, now=now)


def test_never_claimed_item_with_nothing_blocking_is_ready(repo):
    _init(repo)
    _task(repo)
    w = _why(repo)
    assert w["kind"] == "ready" and "nothing holds it" in w["line"]


def test_an_unmet_dependency_names_the_item_it_waits_for(repo):
    _init(repo)
    _task(repo, "T0")
    _task(repo, "T1", needs="T0")
    w = _why(repo, "T1")
    assert w["kind"] == "blocked" and "T0" in w["line"]


def test_paused_and_released_reads_with_who_next_and_owed(repo):
    _init(repo)
    _task(repo)
    _claim(repo)
    assert run_cli(repo, "--agent", AGENT, "pause", "T1", "--note", "review owed")[0] == 0
    w = _why(repo)
    assert w["kind"] == "paused"
    assert f"paused by {AGENT}" in w["line"] and "review owed" in w["line"]
    assert "next:" in w["line"] and "lease released" in w["line"]
    assert w["evidence"]  # the event ids it is built from


def test_a_lapsed_lease_says_who_went_silent(repo):
    _init(repo)
    _task(repo)
    _claim(repo)
    w = _why(repo, at=4_000_000_000.0)  # far past the ttl
    assert w["kind"] == "lapsed" and AGENT in w["line"]


def test_a_live_lease_is_running_and_has_no_reason(repo):
    _init(repo)
    _task(repo)
    _claim(repo)
    events = EventLog(repo).read_all()
    st = fold(events, strict=False)
    lease = st.items["T1"].lease
    assert W.derive(st, Config.load(repo), events, "T1", now=lease.renewed_at + 1) is None


def test_a_bare_release_says_released_by_whom(repo):
    _init(repo)
    _task(repo)
    _claim(repo)
    assert run_cli(repo, "--agent", AGENT, "release", "T1", "--note", "wrong item")[0] == 0
    w = _why(repo)
    assert w["kind"] == "released" and AGENT in w["line"] and "wrong item" in w["line"]


def test_landed_but_not_completed_says_complete_is_owed(repo):
    _init(repo)
    _task(repo)
    EventLog(repo).append("worktree.merged", "T1", {"sha": "abc1234567890def"})
    w = _why(repo)
    assert (
        w["kind"] == "landed" and "abc123456789" in w["line"] and "ddflow complete T1" in w["line"]
    )


def test_a_blocked_item_gives_its_recorded_reason(repo):
    _init(repo)
    _task(repo)
    EventLog(repo).append("item.blocked", "T1", {"reason": "waiting on a vendor"})
    w = _why(repo)
    assert w["kind"] == "blocked" and "waiting on a vendor" in w["line"]


def test_an_unknown_item_has_nothing_to_explain(repo):
    _init(repo)
    st = fold(EventLog(repo).read_all(), strict=False)
    assert W.derive(st, Config.load(repo), [], "nope", now=0.0) is None


def test_show_prints_and_returns_the_why(repo):
    _init(repo)
    _task(repo)
    _claim(repo)
    run_cli(repo, "--agent", AGENT, "pause", "T1", "--note", "review owed")
    _code, out, _e = run_cli(repo, "show", "T1")
    assert any(ln.lstrip().startswith("why ") and "paused by" in ln for ln in out.splitlines())
    _code, out, _e = run_cli(repo, "--json", "show", "T1")
    assert json.loads(out)["why"]["kind"] == "paused"


def test_old_log_without_pause_note_fields_still_renders(repo):
    _init(repo)
    _task(repo)
    EventLog(repo).append("item.paused", "T1", {"note": "old", "holder": AGENT})
    assert "old" in _why(repo)["line"]


def test_a_stopped_lane_remedy_leads_with_the_derived_why():
    from ddflow.services.lanes import Lane, remedy_for
    from ddflow.services.lanes import states as S

    lane = Lane(
        name="lane-a",
        item="T1",
        state=S.STOPPED_UNKNOWN,
        last_event_kind="lease.released",
        why="paused by lane-a at 2026-12-09T10:00: review owed",
    )
    assert remedy_for(lane).startswith("paused by lane-a at 2026-12-09T10:00: review owed; resume")
    bare = Lane(name="lane-a", item="T1", state=S.STOPPED_UNKNOWN, last_event_kind="lease.released")
    assert "last recorded step is lease.released" in remedy_for(bare)  # old logs: as before


def test_the_ledger_fills_why_for_a_stopped_lane_whose_item_was_paused(repo):
    from ddflow.services.lanes.ledger import _item_why

    _init(repo)
    _task(repo)
    _claim(repo)
    run_cli(repo, "--agent", AGENT, "pause", "T1", "--note", "review owed")
    st = fold(EventLog(repo).read_all(), strict=False)
    assert "paused by lane-a" in _item_why(st, Config.load(repo), "T1", 4_000_000_000.0)


def test_paused_and_released_names_who_released_and_when(repo):
    _init(repo)
    _task(repo)
    _claim(repo)
    run_cli(repo, "--agent", AGENT, "pause", "T1", "--note", "review owed")
    w = _why(repo)
    assert f"lease released by {AGENT} at 20" in w["line"] and "tree kept at" in w["line"]
    assert w["by"] == AGENT  # the fence origin is the pause note's author


def test_a_stranded_lane_is_named_with_its_class_and_the_move(repo):
    _init(repo)
    _task(repo)
    EventLog(repo).append(
        "lane.ended", "lane-x", {"lane": "lane-x", "item": "T1", "class": "unfinished"}
    )
    w = _why(repo)
    from ddflow.services.lanes.ended import move_for

    assert w["kind"] == "stranded" and "lane-x" in w["line"] and "unfinished" in w["line"]
    assert move_for("unfinished", "lane-x")[0] in w["line"]  # the move for that class
    assert len(w["evidence"]) == 1 and w["evidence"][0].startswith("e")
    assert w["by"] == "lane-x"


def test_a_released_why_is_attributed_to_the_releaser(repo):
    _init(repo)
    _task(repo)
    _claim(repo)
    run_cli(repo, "--agent", AGENT, "release", "T1", "--note", "wrong item")
    w = _why(repo)
    assert w["kind"] == "released" and w["by"] == AGENT


def test_a_release_after_a_lane_ended_supersedes_the_stranded_reason(repo):
    _init(repo)
    _task(repo)
    EventLog(repo).append(
        "lane.ended", "lane-x", {"lane": "lane-x", "item": "T1", "class": "unfinished"}
    )
    _claim(repo)
    run_cli(repo, "--agent", AGENT, "release", "T1", "--note", "wrong item")
    w = _why(repo)
    assert w["kind"] == "released" and w["by"] == AGENT and "wrong item" in w["line"]
    assert f"released by {AGENT} at 20" in w["line"]


def test_the_order_is_the_log_counter_not_the_timestamp(repo):
    """A lane.ended with the NEWER counter but an OLDER timestamp than the release must win."""
    from ddflow.core.events import Event

    _init(repo)
    _task(repo)
    _claim(repo)
    run_cli(repo, "--agent", AGENT, "release", "T1", "--note", "wrong item")
    events = EventLog(repo).read_all()
    ended = Event(
        kind="lane.ended",
        subject="lane-x",
        data={"lane": "lane-x", "item": "T1", "class": "unfinished"},
        agent="lane-x",
        lamport=max(e.lamport for e in events) + 1,
        ts="2000-01-01T00:00:00Z",  # far older than the release's timestamp
        id="e-forced-counter",
    )
    st = fold(events, strict=False)
    now = 4_000_000_000.0
    assert W.derive(st, Config.load(repo), [*events, ended], "T1", now=now)["kind"] == "stranded"
    older = Event(**{**ended.__dict__, "lamport": 0, "ts": "2999-01-01T00:00:00Z", "id": "e-old"})
    assert W.derive(st, Config.load(repo), [*events, older], "T1", now=now)["kind"] == "released"
