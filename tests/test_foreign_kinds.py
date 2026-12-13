"""An event kind written by a newer or unmerged ddflow does not disable the readers that
decide something (bug B6ce33bb0b4).

An unmerged branch's hooks wrote `commit.authored` into the shared log, and every strict
reader then refused: `trigger evaluate` evaluated nothing and the schedule tick read no
state. The kind's FAMILY (`commit`) was one this code has no handler for at all, so it
could not have changed any record those readers decide from. A new verb of a family this
code does handle can, and is still refused -- as are a newer schema and a newer payload of
a known kind.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.api import schedule as A
from ddflow.core import model as M
from ddflow.core.events import Event
from ddflow.core.upcasters import NewerPayload
from ddflow.infra.log import EventLog
from ddflow.services import installmanifest as IM
from ddflow.services import logview as LV
from ddflow.services import schedule_tick as ST

FOREIGN = "zzfuture.recorded"
KNOWN_FAMILY = "trigger.zz_from_the_future"


def _ev(kind: str, lamport: int = 1, data: dict | None = None, schema: int = 1) -> Event:
    return Event(
        id=f"e{lamport}",
        kind=kind,
        subject="x",
        data=data or {},
        agent="newer",
        lamport=lamport,
        ts="2026-12-13T00:00:00Z",
        schema=schema,
    )


def _write(repo: Path, *events: Event) -> Path:
    shard = repo / ".ddflow" / "events" / "newer.jsonl"
    shard.parent.mkdir(parents=True, exist_ok=True)
    shard.write_text("".join(e.to_json() + "\n" for e in events))
    return shard


@pytest.fixture
def proj(repo: Path) -> Path:
    EventLog(repo, "t").append("cadence.ran", "x", {})
    return repo


def test_the_kinds_under_test_are_unknown_here():
    assert FOREIGN not in M.HANDLERS and KNOWN_FAMILY not in M.HANDLERS
    assert not any(k.startswith("zzfuture.") for k in M.HANDLERS)
    assert any(k.startswith("trigger.") for k in M.HANDLERS)


@pytest.mark.parametrize("data", [{}, {"v": 7}])
def test_a_foreign_family_is_counted_not_refused(data):
    st = M.fold([_ev(FOREIGN, data=data)], strict=True)
    assert sum(st.skipped_kinds.values()) == 1
    assert next(iter(st.skipped_kinds)).startswith(FOREIGN)


def test_the_family_is_the_text_before_the_first_dot():
    with pytest.raises(ValueError, match="unknown event kind"):
        M.fold([_ev("trigger.zz.more")], strict=True)
    assert M.fold([_ev("zzfuture.zz.more")], strict=True).skipped_kinds == {"zzfuture.zz.more": 1}


def test_the_reported_kind_is_counted_by_code_that_has_no_commit_family(monkeypatch):
    """The incident's own kind. Its branch registers it, so drop the family for this test."""
    for kind in [k for k in M.HANDLERS if k.startswith("commit.")]:
        monkeypatch.delitem(M.HANDLERS, kind)
    st = M.fold([_ev("commit.authored")], strict=True)
    assert st.skipped_kinds == {"commit.authored": 1}


def test_a_new_verb_of_a_known_family_is_still_refused():
    with pytest.raises(ValueError, match="unknown event kind"):
        M.fold([_ev(KNOWN_FAMILY)], strict=True)
    with pytest.raises(NewerPayload):
        M.fold([_ev(KNOWN_FAMILY, data={"v": 7})], strict=True)


@pytest.mark.parametrize("kind", [5, None, ["a"], {"a": 1}])
def test_a_line_whose_kind_is_not_text_is_an_unreadable_line(proj, kind):
    """Damage, not a foreign family: the log counts it and the readers refuse, no crash."""
    _write(proj, _ev(kind, 50))
    log = EventLog(proj, "t")

    assert "cadence.ran" in [e.kind for e in log.read_all()]
    assert not [e for e in log.read_all() if e.lamport == 50]
    assert log.skipped_lines == 1
    assert ST.read_state(log) is None
    out = A.trigger_evaluate(proj)
    assert "unparseable" in out.reason, out


def test_a_newer_payload_of_a_known_kind_is_still_refused():
    with pytest.raises(NewerPayload):
        M.fold([_ev("cadence.ran", data={"v": 7})], strict=True)


def test_a_newer_envelope_is_refused_whatever_the_family():
    with pytest.raises(ValueError, match="schema"):
        M.fold([_ev(FOREIGN, schema=99)], strict=True)


def test_the_readers_go_on_over_a_foreign_family_and_keep_its_line(proj):
    shard = _write(proj, _ev(FOREIGN, 50))
    before = shard.read_bytes()
    log = EventLog(proj, "t")

    out = A.trigger_evaluate(proj)
    assert "cannot read" not in out.reason, out
    st = ST.read_state(log)
    assert st is not None and st.skipped_kinds == {FOREIGN: 1}
    assert IM.artifacts(log, "claude") == []
    assert shard.read_bytes() == before, "the event is preserved as written"


def test_the_readers_still_refuse_a_new_verb_of_a_family_they_decide_from(proj):
    _write(proj, _ev(KNOWN_FAMILY, 50))
    log = EventLog(proj, "t")

    out = A.trigger_evaluate(proj)
    assert "cannot read" in out.reason, out
    assert ST.read_state(log) is None


@pytest.mark.parametrize(("event", "refused"), [(FOREIGN, False), (KNOWN_FAMILY, True)])
def test_a_held_view_folds_again_only_to_refuse(proj, monkeypatch, event, refused):
    """A foreign event stays in the log for good: it must not cost a whole replay, under the
    append lock, at every strict read of a held view."""
    _write(proj, _ev(event, 50))
    log = EventLog(proj, "t")
    folds = []
    real = LV.fold
    monkeypatch.setattr(LV, "fold", lambda ev, **kw: folds.append(kw) or real(ev, **kw))

    with LV.log_view():
        LV.view_state(log)
        folds.clear()
        if refused:
            with pytest.raises(ValueError, match="unknown event kind"):
                LV.strict_view(log)
        else:
            assert LV.strict_view(log)[0].skipped_kinds == {FOREIGN: 1}
            assert folds == []


def test_a_held_view_refuses_a_newer_envelope_of_a_foreign_family(proj):
    _write(proj, _ev(FOREIGN, 50, schema=99))
    log = EventLog(proj, "t")
    with LV.log_view():
        LV.view_state(log)
        with pytest.raises(ValueError, match="schema"):
            LV.strict_view(log)
