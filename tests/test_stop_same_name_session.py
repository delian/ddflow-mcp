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
