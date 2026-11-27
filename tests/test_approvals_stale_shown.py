"""An answered approval past its use window says so (Bfe6f6dca6a).

`approvals.use_ttl_s` (3600 s by default) bounds how long an answered approval may be spent,
but `approvals list`, `show` and their JSON kept saying 'approved, 0/1 used' with an expiry a
day ahead, so a coordinator relayed an approval the lane could no longer use.
"""

from __future__ import annotations

import time

import pytest

from ddflow.api import approvals as AP
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E

VERB = "gate.skip.failed_review"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)


def _answered(repo) -> str:
    """An approval requested and answered now (the answer is stamped with the real time)."""
    cfg = Config()
    log = EventLog(repo, "asker")
    canon = Canon(verb=VERB, agent="asker", item="fix-X", target="critic", state="s1")
    now = time.time()
    filed = R.file(log, cfg, fold(log.read_all(), strict=False), canon, reason="r", now=now)
    person = A.resolve_actor(cfg, "me")
    E.answer(log, cfg, filed.id, "approved", actor=person, digest=filed.digest, level=0, now=now)
    return filed.id


def test_an_answer_past_its_use_window_shows_stale_in_show_list_and_json(repo, monkeypatch):
    ask = _answered(repo)
    later = time.time() + Config().approvals.use_ttl_s + 600  # past the use window, before expiry
    monkeypatch.setattr(AP.time, "time", lambda: later)
    shown = AP.approvals_show(repo, ask)
    assert shown.data["approval"]["status"].startswith("stale"), shown.data["approval"]
    assert shown.data["approval"]["usable_until"], shown.data["approval"]
    assert "stale" in shown.data["text"], shown.data["text"]
    listed = AP.approvals_list(repo)
    line = next(ln for ln in listed.data["text"].splitlines() if ask in ln)
    assert "stale" in line, line
    (row,) = [r for r in listed.data["approvals"] if r["id"] == ask]
    assert row["status"].startswith("stale") and row["usable_until"], row


def test_an_answer_inside_its_use_window_is_still_approved(repo):
    ask = _answered(repo)
    shown = AP.approvals_show(repo, ask)
    assert shown.data["approval"]["status"].startswith("approved"), shown.data["approval"]
    assert shown.data["approval"]["usable_until"], shown.data["approval"]
    line = next(ln for ln in AP.approvals_list(repo).data["text"].splitlines() if ask in ln)
    assert "usable until" in line, line  # the list says how long is left, not only afterwards


def test_a_denied_answer_has_no_use_window(repo):
    cfg = Config()
    log = EventLog(repo, "asker")
    canon = Canon(verb=VERB, agent="asker", item="fix-X", target="critic", state="s1")
    now = time.time()
    filed = R.file(log, cfg, fold(log.read_all(), strict=False), canon, reason="r", now=now)
    person = A.resolve_actor(cfg, "me")
    E.answer(log, cfg, filed.id, "denied", actor=person, digest=filed.digest, level=0, now=now)
    shown = AP.approvals_show(repo, filed.id)
    assert shown.data["approval"]["usable_until"] is None, shown.data["approval"]
    assert "usable until" not in shown.data["text"], shown.data["text"]


def test_the_askers_own_view_keeps_a_stale_answer(repo, monkeypatch):
    """roborev 5479: the default `ddflow_session_asks` view must not drop a stale answer."""
    from ddflow.surfaces.declared import approvals as DA

    ask = _answered(repo)
    later = time.time() + Config().approvals.use_ttl_s + 600
    monkeypatch.setattr(AP.time, "time", lambda: later)
    out = DA._asks(repo, {}, "asker")
    assert any(r["id"] == ask and r["status"].startswith("stale") for r in out.data["asks"]), (
        out.data
    )
