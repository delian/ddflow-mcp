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
from ddflow.infra.log import EventLog

FOLDS_PER_BATCH = 1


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
    assert {k: v.outcome for k, v in head.items["T1"].gates.items()} == {
        k: v.outcome for k, v in whole.items["T1"].gates.items()
    }


def test_a_foreign_append_between_the_load_and_ours_is_not_missed(repo):
    """Another agent's event lands after the batch's fold: the held State must not skip it."""
    from ddflow.api._base import _load

    _setup_two_gates(repo)
    with load_scope(follow=True):
        _load(repo)
        EventLog(repo, "someone-else").append("lesson.recorded", "Lx", {"title": "t", "rule": "r"})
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
        EventLog(repo, "someone-else").append("lesson.recorded", "Ly", {"title": "t", "rule": "r"})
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
