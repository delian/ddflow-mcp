"""`complete` refuses an item another agent holds with a live lease, as `merge` does
(B-complete-no-holder-check): completing it released the holder's lease under their work."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from _templates import installed_project

from ddflow.api import lifecycle as LC
from ddflow.api.lifecycle.complete import finish
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.leases import lifecycle


@pytest.fixture
def held(repo) -> Path:
    """An item with nothing to pass, leased by ``holder``."""
    installed_project(repo, ["task", "add", "T1", "--title", "one", "--globs", "a/*"])
    config = repo / ".ddflow" / "config.toml"
    config.write_text(
        config.read_text()
        + "\n[gates]\ntask_pipeline = []\nrequired = []\nrequire_outcome = false\n"
        + '\n[agent]\nreviewer_independence = "off"\n'
    )
    out = LC.claim(repo, "T1", agent="holder", no_worktree=True)
    assert out.exit == 0, out.reason
    return repo


def _item(repo: Path):
    return fold(EventLog(repo, "reader").read_all(), strict=False).items["T1"]


def test_another_agent_cannot_complete_a_held_item(held):
    out = LC.complete(held, "T1", agent="other", model="claude-opus-5")
    assert out.exit == 3, (out.exit, out.reason)
    assert "leased by holder" in out.reason
    item = _item(held)
    assert item.state != "done" and item.lease is not None and item.lease.holder == "holder"


def test_the_check_alone_names_the_holder_too(held):
    out = LC.complete(held, "T1", agent="other", model="claude-opus-5", check=True)
    assert "leased by holder" in (out.reason or str(out.data))


def test_the_holder_completes_its_own_item(held):
    out = LC.complete(held, "T1", agent="holder", model="claude-opus-5")
    assert out.exit == 0, out.reason
    assert _item(held).state == "done"


def test_a_lapsed_lease_holds_nobody_back(held):
    log = EventLog(held, "holder")
    log.append("lease.released", "T1", {"holder": "holder"})
    out = LC.complete(held, "T1", agent="other", model="claude-opus-5")
    assert out.exit == 0, out.reason


def test_a_lease_that_expired_and_is_still_on_the_item_holds_nobody_back(held, monkeypatch):
    later = SimpleNamespace(wall=lambda: time.time() + 10**6)
    monkeypatch.setattr(lifecycle, "CLOCK", later)
    assert _item(held).lease.holder == "holder"  # still there: nobody released it
    out = LC.complete(held, "T1", agent="other", model="claude-opus-5")
    assert out.exit == 0, out.reason


def test_a_claim_made_while_the_completion_is_judged_is_not_released(held, monkeypatch):
    EventLog(held, "holder").append("lease.released", "T1", {"holder": "holder"})
    original = finish._waiters

    def claimed_meanwhile(repo, item):
        out = LC.claim(repo, item, agent="late", no_worktree=True)
        assert out.exit == 0, out.reason
        return original(repo, item)

    monkeypatch.setattr(finish, "_waiters", claimed_meanwhile)
    out = LC.complete(held, "T1", agent="other", model="claude-opus-5")
    assert out.exit == 3, (out.exit, out.reason)
    assert "leased by late" in out.reason
    item = _item(held)
    assert item.state != "done" and item.lease is not None and item.lease.holder == "late"
