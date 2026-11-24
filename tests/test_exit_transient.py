# ruff: noqa: F811  (the `proj` fixture is imported from the run tests, then requested)
"""HR-exit75: a lane that exits 75 (EX_TEMPFAIL, the convention Hermes uses) or is killed by a
recorded restart is a TRANSIENT end: `lane.ended` class `transient`, the lease is released, the
item returns to ready, and the claim does NOT count toward RUNAWAY (`repeat_claims`).

The falsifier: before this item, three lanes that were killed and released counted as three
given-up claims, so RUNAWAY blamed the item for the machine. A transient loop is still bounded by
`[loops].max_transient_per_item`. Only the fake agent ever runs; the pure parts take plain data.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_progress_loops import detect, ev, kinds

from ddflow.adapters import lanes as L
from ddflow.config import Config
from ddflow.core import progress as PR
from ddflow.core.model import fold
from ddflow.services.lanes import ended as EN


def st(state="failed", **kw) -> L.LaneStatus:
    return L.LaneStatus(state=state, **kw)


# --- the pure mapping: exit code and descriptor meaning -> class -------------------------------


@pytest.mark.parametrize(
    ("status", "signals", "want"),
    [
        (st(exit_code=75), (), "transient"),  # the sysexits default, no descriptor entry needed
        (st("exited", exit_code=75), (), "transient"),
        (st(exit_code=3, exit_meaning="transient"), (), "transient"),  # the descriptor says so
        (st(exit_code=1), (), "crash"),
        (
            st(exit_code=75, exit_meaning="limit", limit="exit_code"),
            (),
            "quota_limit",
        ),  # a limit wins
        (st(exit_code=75, exit_meaning="auth"), (), "auth"),
        (st(exit_code=1), ("transient",), "transient"),  # the supervisor saw a recorded restart
        (st(exit_code=75), ("operator_stopped",), "operator_stopped"),  # a signal decides first
        (st(exit_code=75), ("budget_stopped",), "budget_stopped"),
    ],
)
def test_the_class_of_an_end(status, signals, want):
    assert EN.classify(status, signals=signals) == want
    assert "transient" in EN.CLASSES


def test_the_code_is_a_parameter_and_zero_turns_it_off():
    assert EN.classify(st(exit_code=75), transient_code=0) == "crash"
    assert EN.classify(st(exit_code=99), transient_code=99) == "transient"
    assert EN.classify(st("exited", exit_code=0), transient_code=0) == "ok"  # 0 is never transient


def test_the_record_uses_the_configured_code(tmp_path):
    cfg = Config()
    cfg.lanes.transient_exit_code = 99
    written = []
    got = EN.record(
        lambda kind, subject, data: written.append((kind, subject, data)),
        cfg,
        lane="l-1",
        item="X-1",
        status=st(exit_code=99),
    )
    assert got["class"] == "transient" and written[0][0] == "lane.ended"


def test_a_transient_end_has_a_move_that_says_it_costs_no_failure():
    text, cmd = EN.move_for("transient", "l-1")
    assert "not counted" in text and "l-1" in cmd


# --- RUNAWAY: three transient ends do not raise it, three real failures do ---------------------


def _cycles(n, *, transient: bool, start=3):
    """n claim/end/release cycles on T; each lane's end is `lane.ended` of a class."""
    evs = [ev(1, "phase.added", "P", {}), ev(2, "task.added", "T", {"parent": "P"})]
    lam = start
    for i in range(n):
        evs.append(ev(lam, "lease.acquired", "T", {"holder": "a", "at": 100.0 + i, "ttl_s": 999}))
        lam += 1
        klass = "transient" if transient else "crash"
        evs.append(ev(lam, "lane.ended", "T", {"lane": f"l-{i}", "item": "T", "class": klass}))
        lam += 1
        evs.append(ev(lam, "lease.released", "T", {"holder": "a"}))
        lam += 1
    return evs


def test_three_real_failures_still_raise_repeat_claims():
    cfg = Config()
    assert "repeat_claims" in kinds(detect(_cycles(cfg.loops.max_claims_per_item, transient=False)))


def test_three_transient_ends_do_not_raise_repeat_claims():
    cfg = Config()
    n = cfg.loops.max_claims_per_item
    assert "repeat_claims" not in kinds(detect(_cycles(n, transient=True)))
    assert "repeat_claims" not in kinds(detect(_cycles(n * 2, transient=True)))


def test_the_cap_still_stops_a_transient_loop():
    cfg = Config()
    cap = cfg.loops.max_transient_per_item
    under = detect(_cycles(cap - 1, transient=True))
    over = [f for f in detect(_cycles(cap, transient=True)) if f.kind == "repeat_claims"]
    assert "repeat_claims" not in kinds(under)
    assert len(over) == 1 and over[0].count == cap and over[0].threshold == cap
    assert "transient" in over[0].detail  # the finding says WHY it fires


def test_a_transient_attempt_mixed_with_real_ones_counts_only_the_real_ones():
    cfg = Config()
    n = cfg.loops.max_claims_per_item
    real = _cycles(n - 1, transient=False)
    # n transient cycles after the n-1 real ones: the real count stays n-1, under the threshold
    more = _cycles(n, transient=True, start=3 + 3 * (n - 1))[2:]
    assert "repeat_claims" not in kinds(detect(real + more))


def test_the_lane_end_after_the_release_still_marks_its_attempt():
    """`lane.ended` may be written after the lease was released: the latest attempt is marked."""
    evs = [ev(1, "phase.added", "P", {}), ev(2, "task.added", "T", {"parent": "P"})]
    lam = 3
    for i in range(3):
        evs += [
            ev(lam, "lease.acquired", "T", {"holder": "a", "at": 100.0 + i, "ttl_s": 999}),
            ev(lam + 1, "lease.released", "T", {"holder": "a"}),
            ev(lam + 2, "lane.ended", "T", {"lane": f"l-{i}", "item": "T", "class": "transient"}),
        ]
        lam += 3
    assert "repeat_claims" not in kinds(detect(evs))
    work = PR.work(evs, fold(evs, strict=False))["T"]
    assert [a.transient for a in work.attempts] == [True, True, True]


def test_a_lane_ended_event_of_another_class_marks_nothing():
    work = PR.work(_cycles(2, transient=False), fold(_cycles(2, transient=False), strict=False))
    assert [a.transient for a in work["T"].attempts] == [False, False]


# --- the supervisor: exit 75 releases the lease and the item returns to ready ------------------

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _wait import scaled, wait_until  # noqa: E402
from test_spawn_run import (  # noqa: E402, F401 -- the fixtures and helpers of the run tests
    _clean_env,
    proj,
    run,
    spawn,
)

from ddflow.infra.log import EventLog  # noqa: E402


def _exiting_agent(tmp_path: Path, code: int) -> None:
    """A fake `claude` that prints its recording and exits with ``code``."""
    import test_spawn_run as SR

    p = tmp_path / "bin" / "claude"
    p.write_text(
        SR.WRAPPER.format(
            py=sys.executable, fake=str(SR.FAKE_AGENT), recording=str(tmp_path / "recording.jsonl"),
            hang=f', "--exit", "{code}"',
        )
    )  # fmt: skip
    p.chmod(0o755)


def _events(repo: Path, kind: str, item: str) -> list[dict]:
    out = []
    for f in (repo / ".ddflow" / "events").glob("*.jsonl"):
        for ln in f.read_text().splitlines():
            e = json.loads(ln)
            if e["kind"] == kind and e.get("subject") == item:
                out.append(e)
    return out


def _lane_ended(proj, tmp_path, code: int) -> list[dict]:
    _exiting_agent(tmp_path, code)
    c, got, raw = run(proj)
    assert c == 0, raw
    lane = got["lane"]["id"]
    wait_until(lambda: spawn(proj, "status", lane)[1]["lane"].get("state") == "ended", scaled(60))
    return _events(proj, "lane.ended", "X-1")


def test_a_lane_that_exits_75_is_transient_and_its_lease_is_released(proj, tmp_path):
    ended = _lane_ended(proj, tmp_path, 75)
    assert [e["data"]["class"] for e in ended] == ["transient"], ended
    assert ended[0]["data"]["exit_code"] == 75
    released = _events(proj, "lease.released", "X-1")
    assert released, "the lease of a transient end is released: the item returns to ready"
    # the item is not held any more: a claim by another agent would not be refused for a live lease
    from ddflow.core.model import fold

    state = fold(EventLog(proj, "x").read_all(), strict=False)
    assert not state.items["X-1"].lease


def test_a_lane_that_exits_1_is_a_crash_and_its_lease_is_left_alone(proj, tmp_path):
    ended = _lane_ended(proj, tmp_path, 1)
    assert [e["data"]["class"] for e in ended] == ["crash"], ended
    assert not _events(proj, "lease.released", "X-1")  # only a transient end releases
