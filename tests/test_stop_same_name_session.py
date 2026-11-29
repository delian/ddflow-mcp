"""Bb065a37591: a reviewer run in an item's worktree wears the holder's NAME, not its claim.

fix-B900f0b671b made `stop` and `pause` leave a live claim to its holder. But a holder that
claimed with no `--agent` IS the tree-derived default, and so is every other process standing
in that tree with no name of its own: a reviewer agent (roborev/kilo) obeying "before ending:
ddflow stop" has the same name and still paused and released the live claim. A tree-derived
name is a place, not an agent, so it does not prove who is asking: the control session that
made the claim does (`lane.owned`, RS-owner-epoch). Another session wearing the name acts for
nobody while the claim is live.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.api import lifecycle as A
from ddflow.api.lifecycle import leaving as P
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra import procowner as PO
from ddflow.infra.log import EventLog
from ddflow.services import harnessreg as HR
from ddflow.services.lanes import owner as OW

NOTE = "review agent leaving"


def session(name: str, pid: int) -> PO.Instance:
    return PO.Instance(session=name, boot_id="boot-1", pidns="ns", host="h", pid=pid, start="1")


HOLDER, REVIEWER = session("holder-session", 100), session("reviewer-session", 200)


def _item(repo, item="T1"):
    return fold(EventLog(repo).read_all(), strict=False).items[item]


@pytest.fixture
def tree(repo, monkeypatch) -> Path:
    """T1 claimed from inside its own worktree with NO --agent, by the holder's control session:
    the lease holder is the tree-derived default name."""
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    assert run_cli(repo, "init")[0] == 0
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    assert run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "a.py")[0] == 0
    seeded = A.claim(repo, "T1", agent="seed")  # makes the tree
    assert seeded.exit == 0, seeded.reason
    where = Path(seeded.data["worktree"])
    assert A.release(repo, "T1", agent="seed").exit == 0
    monkeypatch.chdir(where)
    monkeypatch.setattr(OW, "current_instance", lambda cfg: HOLDER)
    claimed = A.claim(repo, "T1", agent="", called_from=where)
    assert claimed.exit == 0, claimed.reason
    holder = _item(repo).lease.holder
    assert holder not in ("seed", "") and "T1" in holder, holder  # the tree-derived default
    assert OW.latest(EventLog(repo).read_all())[holder].session == "holder-session"
    return where


def as_session(monkeypatch, who: PO.Instance | None) -> None:
    monkeypatch.setattr(OW, "current_instance", lambda cfg: who)


def test_another_session_wearing_the_trees_name_does_not_stop_the_live_claim(
    repo, tree, monkeypatch
):
    holder = _item(repo).lease.holder
    as_session(monkeypatch, REVIEWER)
    out = P.stop(repo, agent="", called_from=tree)
    assert not out.data.get("paused"), out.data
    assert out.exit == 2 and "holder-session" in out.reason and "claim T1" in out.reason
    it = _item(repo)
    assert it.lease is not None and it.lease.holder == holder and not it.paused


def test_another_session_wearing_the_trees_name_cannot_pause_the_live_claim(
    repo, tree, monkeypatch
):
    holder = _item(repo).lease.holder
    as_session(monkeypatch, REVIEWER)
    out = A.pause(repo, "T1", note=NOTE, agent="", called_from=tree)
    assert out.exit == 3 and "control session" in out.reason, out.reason
    assert _item(repo).lease.holder == holder and not _item(repo).paused


def test_the_refusal_names_the_real_holder_of_another_lanes_item(repo, tree, monkeypatch):
    """The tree-name explanation is for a claim under that name only: an item a NAMED lane
    holds is refused with its holder, not with a route that cannot work."""
    assert run_cli(repo, "task", "add", "T2", "--title", "T2", "--globs", "b.py")[0] == 0
    assert A.claim(repo, "T2", agent="alice", no_worktree=True).exit == 0
    as_session(monkeypatch, REVIEWER)
    out = A.pause(repo, "T2", note=NOTE, agent="", called_from=tree)
    assert out.exit == 3 and "held by alice" in out.reason, out.reason
    assert "control session" not in out.reason and "ddflow claim T2" not in out.reason


def test_a_caller_under_no_known_session_is_not_the_owner_either(repo, tree, monkeypatch):
    """A reviewer whose harness ddflow cannot see has no session to show: it is not the owner."""
    holder = _item(repo).lease.holder
    as_session(monkeypatch, None)
    out = P.stop(repo, agent="", called_from=tree)
    assert not out.data.get("paused") and _item(repo).lease.holder == holder


def test_the_holders_own_session_still_stops_and_pauses_its_item(repo, tree, monkeypatch):
    as_session(monkeypatch, HOLDER)
    out = P.stop(repo, agent="", called_from=tree, auto=True)
    assert out.data.get("paused") == ["T1"], out.data
    assert _item(repo).lease is None


def test_the_same_session_in_a_new_process_life_is_still_the_owner(repo, tree, monkeypatch):
    as_session(monkeypatch, session("holder-session", 999))
    out = A.pause(repo, "T1", note=NOTE, agent="", called_from=tree)
    assert out.exit == 0, out.reason


def test_a_named_holder_is_not_asked_for_its_session(repo, monkeypatch):
    """A lane that names itself is who it says (`--agent`, DDFLOW_AGENT): a lane resumed in a
    new session under the same identity keeps stopping its own work."""
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "a.py")[0] == 0
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="lane-a").exit == 0
    as_session(monkeypatch, REVIEWER)
    out = P.stop(repo, agent="lane-a", auto=True)
    assert out.data.get("paused") == ["T1"], out.data


def as_real_subprocess_session(monkeypatch, tmp_path, session_id: str | None) -> None:
    """Make the NEXT real CLI process sessionless, or a child of this control session.

    No ``current_instance`` stub: process ancestry and the harness's own environment are the
    production discovery path. The empty session directory keeps an ambient outer harness out.
    """
    monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    monkeypatch.setenv("DDFLOW_LANE_OWNER_SESSIONS_DIR", str(tmp_path / "no-sessions"))
    for var in HR.session_env_vars():
        monkeypatch.delenv(var, raising=False)
    if session_id:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session_id)


def test_the_control_session_port_never_makes_an_empty_session_instance(
    repo, monkeypatch, tmp_path
):
    """An absent harness session and an Instance(session="") are not interchangeable."""
    as_real_subprocess_session(monkeypatch, tmp_path, None)
    cfg = Config.load(repo)
    assert OW.current_instance(cfg) is None


def _cli_ok(result: tuple[int, str, str]) -> None:
    code, out, err = result
    assert code == 0, out + err


def _pause_refused(result: tuple[int, str, str]) -> None:
    code, out, err = result
    assert code == 3, out + err
    assert "session" in out + err, out + err


def _lease_session(repo, item: str, session_id: str) -> None:
    lease = _item(repo, item).lease
    assert lease is not None
    assert lease.session == session_id


def _wrong_session_cannot_pause_or_stop(repo, call) -> None:
    _pause_refused(call(HOLDER.session, "pause", "T1", "--note", NOTE))
    _lease_session(repo, "T1", "")
    assert not _item(repo, "T1").paused

    # The production stop loop selects T2 alone. Once T2 is released, S1's stale lane-owner
    # record still gives it no route into T1: stop absorbs that foreign claim as nothing held.
    _cli_ok(call(HOLDER.session, "stop", "--auto"))
    _lease_session(repo, "T1", "")
    assert not _item(repo, "T1").paused
    assert _item(repo, "T2").lease is None
    assert _item(repo, "T2").paused
    code, out, err = call(HOLDER.session, "stop", "--auto")
    assert code == 2, out + err
    _lease_session(repo, "T1", "")
    assert not _item(repo, "T1").paused


def _initial_claim_event_sessions(repo) -> None:
    events = EventLog(repo).read_all()
    acquired = [e for e in events if e.kind == "lease.acquired" and e.subject in {"T1", "T2"}]
    renewed = [e for e in events if e.kind == "lease.renewed" and e.subject in {"T1", "T2"}]
    assert [e.data["session"] for e in acquired] == ["", HOLDER.session]
    assert [e.data["session"] for e in renewed] == ["", HOLDER.session]
    _lease_session(repo, "T1", "")


def _release_and_reclaim_between_sessions(repo, call) -> None:
    # Release/reclaim is the supported handoff: S1 can adopt and leave T1; a sessionless process
    # can then claim it back, and S1 is once again refused rather than matching by lane name.
    _cli_ok(call(None, "pause", "T1", "--note", NOTE))
    assert _item(repo, "T1").lease is None
    _cli_ok(call(HOLDER.session, "claim", "T1", "--no-worktree"))
    _lease_session(repo, "T1", HOLDER.session)
    _cli_ok(call(HOLDER.session, "pause", "T1", "--note", NOTE))
    _cli_ok(call(None, "claim", "T1", "--no-worktree"))
    _lease_session(repo, "T1", "")
    _pause_refused(call(HOLDER.session, "pause", "T1", "--note", NOTE))
    _cli_ok(call(HOLDER.session, "claim", "T2", "--no-worktree"))


def _all_runtime_claim_events_have_sessions(repo) -> None:
    events = EventLog(repo).read_all()
    claim_events = [
        e
        for e in events
        if e.kind in {"lease.acquired", "lease.renewed"} and e.subject in {"T1", "T2"}
    ]
    assert all("session" in e.data for e in claim_events)
    acquired = [e for e in claim_events if e.kind == "lease.acquired"]
    assert [e.data["session"] for e in acquired] == [
        "",
        HOLDER.session,
        HOLDER.session,
        "",
        HOLDER.session,
    ]


def test_two_process_claims_use_each_leases_session_not_the_latest_lane_owner(
    repo, monkeypatch, tmp_path
):
    """B77ddbe67ec: real processes share a lane name, never one claim ownership fact."""
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    _cli_ok(run_cli(repo, "init"))
    for item, glob in (("T1", "a.py"), ("T2", "b.py")):
        _cli_ok(run_cli(repo, "task", "add", item, "--title", item, "--globs", glob))

    def call(session_id: str | None, *argv: str) -> tuple[int, str, str]:
        as_real_subprocess_session(monkeypatch, tmp_path, session_id)
        return run_cli(repo, *argv)

    # Two separate claims AND same-holder re-claims (lease.acquired / lease.renewed).
    for session_id, item in ((None, "T1"), (HOLDER.session, "T2")):
        for _ in range(2):
            _cli_ok(call(session_id, "claim", item, "--no-worktree"))

    _wrong_session_cannot_pause_or_stop(repo, call)
    _initial_claim_event_sessions(repo)
    _release_and_reclaim_between_sessions(repo, call)
    _all_runtime_claim_events_have_sessions(repo)


def test_claiming_again_from_the_new_session_makes_it_the_owner(repo, tree, monkeypatch):
    """The way back for a holder that really moved to another session: the route the refusal
    names."""
    as_session(monkeypatch, REVIEWER)
    assert A.pause(repo, "T1", note=NOTE, agent="", called_from=tree).exit == 3
    assert A.claim(repo, "T1", agent="", called_from=tree).exit == 0
    assert A.pause(repo, "T1", note=NOTE, agent="", called_from=tree).exit == 0


def test_a_lapsed_claim_is_still_handed_back_from_its_tree(repo, tree, monkeypatch):
    """The tree exception (R63d0066ef7) is untouched: the holder is gone, its lease lapsed."""
    lease = _item(repo).lease
    late = lease.renewed_at + lease.ttl_s + Config.load(repo).lease.grace_s + 60
    monkeypatch.setattr(P, "_now", lambda: late)
    as_session(monkeypatch, REVIEWER)
    out = P.stop(repo, agent="", called_from=tree)
    assert out.data.get("paused") == ["T1"], out.data


def test_fence_off_does_not_ask(repo, tree, monkeypatch):
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + '\n[lane_owner]\nfence = "off"\n')
    as_session(monkeypatch, REVIEWER)
    out = P.stop(repo, agent="", called_from=tree, auto=True)
    assert out.data.get("paused") == ["T1"], out.data
