"""`ddflow cadence` lists phases created since `[cadence].unproven_since` that have had
zero completions in the trailing `[cadence].unproven_window_days`, each tagged unproven
and carrying a review-by date.

From FOC-unproven-tag (decision D-scope-focus-2026-11): report only -- the operator reviews
the list, nothing is abandoned or merged. The falsifier is that the cadence lists nothing
to review although phases have zero completions, so these tests hold the evaluator to
listing exactly the eligible phases and none of the proven or out-of-scope ones.
"""

from __future__ import annotations

from pathlib import Path

from ddflow.config import Config
from ddflow.core import clock
from ddflow.core.model import Item, State
from ddflow.services.cadence import DueContext, unproven_phases

NOW = clock.epoch("2026-11-15T00:00:00Z")


def _ctx(*items: Item, now: float = NOW, **knobs: object) -> DueContext:
    cfg = Config()
    cfg.cadence.unproven_since = str(knobs.get("unproven_since", "2026-10-20"))
    cfg.cadence.unproven_window_days = int(knobs.get("unproven_window_days", 30))
    st = State()
    for item in items:
        st.items[item.id] = item
    return DueContext(Path("."), cfg, st, {}, now=now)


def _phase(id: str, created: str, state: str = "open") -> Item:
    return Item(id=id, kind="phase", state=state, created_at=created)


def _task(
    id: str, phase: str, completed_at: str = "", created_at: str = "2026-09-01T00:00:00Z"
) -> Item:
    # A task created BEFORE the trailing window (the phase itself is created inside it), so
    # the completion test proves the evaluator filters on completed_at, not created_at: a
    # wrong evaluator that reads created_at sees the task as created outside the window.
    return Item(
        id=id,
        kind="task",
        parent=phase,
        state="done" if completed_at else "open",
        completed_at=completed_at,
        created_at=created_at,
    )


def _ids(due) -> list[str]:
    return [d["phase"] for d in due]


def test_lists_a_phase_with_zero_completions_and_a_review_by_date():
    due = unproven_phases(_ctx(_phase("P-new-open", "2026-10-25T00:00:00Z")))
    assert [d["phase"] for d in due] == ["P-new-open"]
    assert due[0]["review_by"][:10] == "2026-11-24"


def test_skips_a_phase_with_a_completion_in_the_window():
    due = unproven_phases(
        _ctx(
            _phase("P-new-open", "2026-10-25T00:00:00Z"),
            _task("P-new-open.T1", "P-new-open", "2026-10-26T00:00:00Z"),
        )
    )
    assert _ids(due) == []


def test_a_future_completed_at_does_not_count_as_a_completion_in_the_window():
    # Clock skew: a DONE task whose completed_at is LATER than `now` is not a completion
    # in the trailing window, so the phase is still reported unproven (the window is
    # bounded above by `now`, not every future stamp).
    due = unproven_phases(
        _ctx(
            _phase("P-future", "2026-10-25T00:00:00Z"),
            _task("P-future.T1", "P-future", completed_at="2026-12-01T00:00:00Z"),
        )
    )
    assert [d["phase"] for d in due] == ["P-future"]


def test_a_done_task_with_no_readable_completed_at_does_not_prove_the_phase():
    # The window SPANS the Unix epoch (now in Jan 1970, 30-day window, so `since` < 0): if a
    # missing completed_at parsed to a 0.0 sentinel it would land inside [since, now] and
    # wrongly prove the phase. NaN (no comparison reaches it) keeps the phase unproven.
    due = unproven_phases(
        _ctx(
            _phase("P-nostamp", "1970-01-05T00:00:00Z"),
            Item(
                id="P-nostamp.T1",
                kind="task",
                parent="P-nostamp",
                state="done",
                completed_at="",
                created_at="1970-01-05T00:00:00Z",
            ),
            now=clock.epoch("1970-01-15T00:00:00Z"),
            unproven_since="1970-01-01",
            unproven_window_days=30,
        )
    )
    assert [d["phase"] for d in due] == ["P-nostamp"]


def test_a_phase_created_at_the_cutoff_is_still_eligible():
    # The created_at guard must not skip a phase created exactly at the cutoff (a 0.0
    # sentinel would make the Unix-epoch cutoff unreadable; NaN + `>= cutoff` keeps it).
    due = unproven_phases(
        _ctx(
            _phase("P-epoch", "1970-01-01T00:00:00Z"),
            now=clock.epoch("1970-01-15T00:00:00Z"),
            unproven_since="1970-01-01",
            unproven_window_days=30,
        )
    )
    assert [d["phase"] for d in due] == ["P-epoch"]


def test_skips_a_phase_created_before_the_cutoff():
    due = unproven_phases(
        _ctx(
            _phase("P-old-open", "2026-10-19T23:59:59Z"),
        )
    )
    assert _ids(due) == []


def test_skips_a_phase_already_done():
    due = unproven_phases(
        _ctx(
            _phase("P-now-done", "2026-10-25T00:00:00Z", state="done"),
        )
    )
    assert _ids(due) == []


def test_skips_a_phase_whose_completion_is_older_than_the_window():
    # A completion before the trailing window does not prove the phase: with a 5-day
    # window, a task completed on 2026-10-26 leaves the phase unproven on 2026-11-15.
    due = unproven_phases(
        _ctx(
            _phase("P-stale", "2026-10-25T00:00:00Z"),
            _task("P-stale.T1", "P-stale", "2026-10-26T00:00:00Z"),
            unproven_window_days=5,
        )
    )
    assert [d["phase"] for d in due] == ["P-stale"]


def test_a_malformed_since_reports_it_could_not_check_instead_of_nothing():
    due = unproven_phases(_ctx(_phase("P-new-open", "2026-10-25T00:00:00Z"), unproven_since="oops"))
    assert due and "could not parse" in due[0]["since"]


def test_it_is_registered_in_the_cadence_due_list():
    from ddflow.services.cadence import evaluators

    assert "unproven" in evaluators()


def test_the_unproven_window_knob_refuses_an_unbounded_day_count_at_load(tmp_path):
    import pytest

    from ddflow.config import Config
    from ddflow.config._errors import InvalidValue

    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text(
        "[cadence]\nunproven_window_days = 1000000000\n", encoding="utf-8"
    )
    with pytest.raises(InvalidValue, match=r"cadence\.unproven_window_days"):
        Config.load(tmp_path, env={})


def test_the_unproven_since_knob_refuses_a_non_date_at_load(tmp_path):
    import pytest

    from ddflow.config import Config
    from ddflow.config._errors import InvalidValue

    (tmp_path / ".ddflow").mkdir()
    for bad in ("2026-13-01", "2026-1-1", "2026-02-30", "oops"):
        (tmp_path / ".ddflow" / "config.toml").write_text(
            f'[cadence]\nunproven_since = "{bad}"\n', encoding="utf-8"
        )
        with pytest.raises(InvalidValue, match=r"cadence\.unproven_since"):
            Config.load(tmp_path, env={})
