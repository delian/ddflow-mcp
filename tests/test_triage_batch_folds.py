"""A triage batch folds the log once (bug B2cd3eb0396).

`triage` loads the project, appends, then loads it AGAIN to read the settled counts, so each
entry folded the whole log (seconds apiece at 300k events) and a batch could not share one fold.
The batch now runs in a following `load_scope`: each appended event is applied to the held State
(`core.model.extend`). The budget is counted in whole-log folds, as tests/test_cli_latency.py does.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_review_triage_combined_numbers import _setup_two_gates, _triaged

import ddflow.api.review as api
from ddflow.api._base import load_scope
from ddflow.core.model import fold
from ddflow.infra.log import APPEND_HOOKS, EventLog

FOLDS_PER_BATCH = 1


def _foreign(repo, subject):
    """An event another PROCESS writes: it reaches the log but runs none of this process's hooks."""
    held = list(APPEND_HOOKS)
    APPEND_HOOKS.clear()
    try:
        EventLog(repo, "someone-else").append(
            "lesson.recorded", subject, {"title": "t", "rule": "r"}
        )
    finally:
        APPEND_HOOKS.extend(held)


def _entries():
    return [
        {
            "finding": "dddd4444dddd4444",
            "verdict": "confirmed",
            "probe": "fixed d1.py:5 in abc1234",
        },
        {
            "finding": "eeee5555eeee5555",
            "verdict": "confirmed",
            "probe": "fixed pkg/d2.py:12 in abc1234",
        },
    ]


def _batch(repo):
    """`review triage --batch` itself (the product path, not a scope the test supplies)."""
    return api.triage_batch(repo, "T1", gate="rubber_duck", entries=_entries())


@pytest.fixture
def folds(monkeypatch):
    calls: list[int] = []
    real = fold

    def counting(events, **kw):
        calls.append(len(events))
        return real(events, **kw)

    monkeypatch.setattr("ddflow.api._base.fold", counting)
    return calls


def test_a_triage_batch_folds_the_log_once(repo, folds):
    _setup_two_gates(repo)
    folds.clear()
    out = _batch(repo)
    assert out.exit == 0, out
    assert len(_triaged(repo)) == 2
    assert len(folds) <= FOLDS_PER_BATCH, f"folded {len(folds)} times: {folds}"


def test_the_followed_state_equals_a_fresh_fold(repo):
    _setup_two_gates(repo)
    from ddflow.api._base import _load

    with load_scope(follow=True):
        _, _, st = _load(repo)
        for e in _entries():
            api.triage(repo, "T1", gate="rubber_duck", **e)
        fresh = fold(EventLog(repo).read_all(), strict=False)
        assert st.event_count == fresh.event_count
        assert st.items["T1"].triage == fresh.items["T1"].triage


def test_extend_equals_fold_of_the_whole(repo):
    from ddflow.core.model import extend

    _setup_two_gates(repo)
    events = EventLog(repo).read_all()
    head = fold(events[:-2], strict=False)
    extend(head, events[-2:], strict=False)
    whole = fold(events, strict=False)
    assert head.event_count == whole.event_count
    assert head.last_lamport == whole.last_lamport
    assert head.items.keys() == whole.items.keys()
    assert head.items["T1"].triage == whole.items["T1"].triage
    assert vars(head.items["T1"]) == vars(whole.items["T1"])
    assert {k: v.outcome for k, v in head.items["T1"].gates.items()} == {
        k: v.outcome for k, v in whole.items["T1"].gates.items()
    }


def test_a_foreign_append_between_the_load_and_ours_is_not_missed(repo):
    """Another agent's event lands after the batch's fold: the held State must not skip it."""
    from ddflow.api._base import _load

    _setup_two_gates(repo)
    with load_scope(follow=True):
        _load(repo)
        _foreign(repo, "Lx")
        api.triage(repo, "T1", gate="rubber_duck", **_entries()[0])
        _, _, st = _load(repo)
        fresh = fold(EventLog(repo).read_all(), strict=False)
        assert st.event_count == fresh.event_count
        assert "Lx" in st.lessons


def test_a_foreign_append_after_our_append_is_seen_by_the_next_load(repo):
    """Another writer lands an event after the batch's last append: the next load must not be
    the held State, which has not seen it (the decision would rest on a stale view)."""
    from ddflow.api._base import _load

    _setup_two_gates(repo)
    with load_scope(follow=True):
        api.triage(repo, "T1", gate="rubber_duck", **_entries()[0])
        _foreign(repo, "Ly")
        _, _, st = _load(repo)
        assert "Ly" in st.lessons


def test_an_append_from_another_thread_drops_the_held_load_instead_of_mutating_it(repo):
    import threading

    from ddflow.api._base import _load

    _setup_two_gates(repo)
    with load_scope(follow=True):
        _, _, st = _load(repo)
        before = st.event_count
        t = threading.Thread(
            target=lambda: EventLog(repo, "other").append(
                "lesson.recorded", "Lz", {"title": "t", "rule": "r"}
            )
        )
        t.start()
        t.join()
        assert st.event_count == before  # not extended from a context that does not own it
        _, _, fresh = _load(repo)
        assert "Lz" in fresh.lessons


def test_a_foreign_event_between_two_own_appends_is_not_lost(repo):
    """Own E1, foreign E2, own E3: E3 is not the next lamport the held State could take, so the
    hook drops the held load and the next `_load` folds E2 in (it never reports a State with E3
    and without E2)."""
    from ddflow.api._base import _load

    _setup_two_gates(repo)
    with load_scope(follow=True):
        _load(repo)
        mine = EventLog(repo, "me")
        mine.append("lesson.recorded", "L1", {"title": "t", "rule": "r"})
        _foreign(repo, "L2")
        mine.append("lesson.recorded", "L3", {"title": "t", "rule": "r"})
        _, _, st = _load(repo)
        assert {"L1", "L2", "L3"} <= set(st.lessons)


def test_a_followed_state_no_longer_claims_the_events_it_was_folded_from(repo):
    """The held State moves past the list it was folded from, so `events_of` must say None and
    a reader (`status`, `brief`) reads the log again instead of pairing them."""
    from ddflow.api._base import _load, events_of

    _setup_two_gates(repo)
    with load_scope(follow=True):
        _, _, st = _load(repo)
        assert events_of(st) is not None
        EventLog(repo, "me").append("lesson.recorded", "L1", {"title": "t", "rule": "r"})
        assert events_of(st) is None


def test_extend_refuses_session_text_whose_adoption_fold_decides(repo):
    from ddflow.core.model import extend

    _setup_two_gates(repo)
    log = EventLog(repo, "me")
    log.append("session.note", "S1", {"text": "orphan"})
    adopter = log.append("session.note", "S2", {"text": "orphan", "adopted_from": "S1"})
    st = fold(EventLog(repo).read_all()[:-1], strict=False)
    with pytest.raises(ValueError):
        extend(st, [adopter])


def test_extend_refuses_an_event_that_is_not_after_the_state(repo):
    from ddflow.core.model import extend

    _setup_two_gates(repo)
    events = EventLog(repo).read_all()
    st = fold(events, strict=False)
    with pytest.raises(ValueError):
        extend(st, [events[0]])


def test_two_writers_of_one_clone_never_share_a_lamport(repo):
    """The next lamport is taken under the append lock, so the log's highest value moves on every
    append of this clone: the `highest_lamport` freshness check cannot miss a same-clone writer."""
    a, b = EventLog(repo, "writer-a"), EventLog(repo, "writer-b")
    seen = []
    for i in range(4):
        seen.append(a.append("lesson.recorded", f"A{i}", {"title": "t", "rule": "r"}).lamport)
        seen.append(b.append("lesson.recorded", f"B{i}", {"title": "t", "rule": "r"}).lamport)
        assert b.highest_lamport() == seen[-1]
    assert len(set(seen)) == len(seen)


def test_extend_refuses_an_adopted_original_arriving_after_the_adoption(repo):
    from ddflow.core.model import extend

    _setup_two_gates(repo)
    log = EventLog(repo, "me")
    log.append("session.note", "S2", {"text": "orphan", "adopted_from": "S1"})
    original = log.append("session.note", "S1", {"text": "orphan"})
    st = fold(EventLog(repo).read_all()[:-1], strict=False)
    with pytest.raises(ValueError):
        extend(st, [original])
