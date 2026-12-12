"""One ``lane.ended`` record per launched lane's run (XA-lane-end-record).

The falsifier of the item: no event kind ``lane.ended`` existed, so a lane that hit a 429 left
nothing but "stopped (reason unknown)". No model, no network: statuses are built by hand or
come from the scripted ``FakeLane``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lanes_fixture import T0, Log, build_inputs

from ddflow.adapters import lanes as L
from ddflow.adapters.fakes.lanes import FakeLane
from ddflow.api import lane_views
from ddflow.config import Config
from ddflow.core import eventkinds as EK
from ddflow.core.model import HANDLERS, fold
from ddflow.services import lanes as LN
from ddflow.services import swarm_metrics as SM
from ddflow.services.lanes import ended as EN
from ddflow.services.lanes import states as S

REPO = Path(__file__).resolve().parent.parent


def test_no_ended_record_is_registered_for_a_launched_lane():
    out = subprocess.run(
        ["git", "grep", "-lnF", "lane.ended", "--", "ddflow"],
        cwd=REPO,
        capture_output=True,
        text=True,
    ).stdout
    assert out.strip(), "no event kind lane.ended exists: a lane's end is never recorded"


def quota_status() -> L.LaneStatus:
    """What the driver reports for a lane that hit a 429 (limit detected from a message)."""
    return L.LaneStatus(
        state="failed",
        exit_code=1,
        limit="message",
        reset="at 17",
        session="sess-1",
        events=3,
        skipped=1,
    )


class Sink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, kind: str, subject: str, data: dict) -> None:
        self.calls.append((kind, subject, data))


def test_a_lane_that_hits_a_429_records_class_quota_limit():
    sink = Sink()
    usage = EN.usage_of([L.LaneEvent(1, "l", "usage", {"cost": 0.25, "tokens": 900})])
    got = EN.record(
        sink,
        Config(),
        lane="lane-a",
        item="X-1",
        status=quota_status(),
        harness="kilo",
        model="m",
        route="r",
        usage=usage,
    )
    assert [(k, s) for k, s, _ in sink.calls] == [("lane.ended", "X-1")]
    data = sink.calls[0][2]
    assert data == got
    assert data["class"] == "quota_limit"
    assert (data["limit"], data["reset"], data["session"]) == ("message", "at 17", "sess-1")
    assert (data["events"], data["skipped"], data["dropped"]) == (3, 1, 0)
    assert data["cost_usd"] == 0.25 and data["tokens"] == {"total": 900}
    assert (data["lane"], data["item"], data["harness"], data["model"], data["route"]) == (
        "lane-a",
        "X-1",
        "kilo",
        "m",
        "r",
    )


def test_unreported_cost_is_null_never_zero():
    data = EN.build(lane="l", item="X", status=L.LaneStatus(state="exited", exit_code=0))
    assert data["cost_usd"] is None and data["tokens"] is None
    nocost = EN.usage_of([L.LaneEvent(1, "l", "usage", {"cost": None, "tokens": None})])
    assert nocost.cost_usd is None and nocost.tokens is None


def st(state="failed", **kw) -> L.LaneStatus:
    return L.LaneStatus(state=state, **kw)


@pytest.mark.parametrize(
    ("status", "usage", "signals", "want"),
    [
        (st("exited", exit_code=0), None, (), "ok"),
        (st("exited", exit_code=0, detail=L.NO_RESULT_DETAIL), None, (), "no_result"),
        (st(exit_code=2, exit_meaning="error"), None, (), "crash"),
        (st("stopped"), None, (), "crash"),
        (st(exit_code=3, exit_meaning="auth"), None, (), "auth"),
        (st(exit_code=75, exit_meaning="limit", limit="exit_code"), None, (), "quota_limit"),
        (st(exit_code=1), EN.Usage(model_error=True), (), "model_unavailable"),
        (st("running"), None, (), "unchecked"),
        (st(exit_code=1), None, ("budget_stopped",), "budget_stopped"),
        (st(exit_code=1), None, ("idle_timeout",), "idle_timeout"),
        (st(exit_code=1), None, ("lease_lost",), "lease_lost"),
        (st(exit_code=1), None, ("permission_stall",), "permission_stall"),
        (st(exit_code=1), None, ("operator_stopped",), "operator_stopped"),
        (st(), None, ("launch_failed",), "launch_failed"),
        (st(), None, ("refused",), "refused"),
        (st(exit_code=75, limit="message"), None, ("budget_stopped",), "budget_stopped"),
    ],
)
def test_classification(status, usage, signals, want):
    assert EN.classify(status, usage=usage, signals=signals) == want
    assert want in EN.CLASSES


def test_an_unknown_signal_is_refused():
    with pytest.raises(ValueError, match="unknown end signal"):
        EN.classify(st(), signals=("because",))


def test_a_404_error_event_reads_as_model_unavailable():
    pats = Config().lanes.end_model_patterns
    ev = [L.LaneEvent(1, "l", "error", {"message": "404 model kimi-x not found"})]
    assert EN.usage_of(ev, pats).model_error
    assert not EN.usage_of(ev, ["(unclosed"]).model_error  # a bad pattern is skipped


def test_the_fake_lane_runs_end_ok_and_without_a_result():
    lane = FakeLane([("started", {"session": "s"}), ("settled", {})], exit_code=0)
    h = lane.start(L.LaunchSpec(name="a", argv=("x",)))
    list(lane.events(h))
    assert EN.classify(lane.status(h)) == "ok"
    lane = FakeLane([("started", {"session": "s"})], exit_code=0)
    h = lane.start(L.LaunchSpec(name="a", argv=("x",)))
    list(lane.events(h))
    assert EN.classify(lane.status(h)) == "no_result"


def test_the_knob_off_writes_nothing():
    cfg = Config()
    cfg.lanes.end_record = False
    sink = Sink()
    assert EN.record(sink, cfg, lane="l", item="X", status=quota_status()) is None
    assert sink.calls == []


def test_the_kinds_are_registered_and_folded():
    declared = {k.name for k in EK.load_dir()}
    kinds = {"lane.ended", "lane.budget_warned", "lane.budget_stopped", "lane.cap_unenforced"}
    assert kinds <= declared and kinds <= set(HANDLERS)


def _stopped_lane(*, ended_at: float | None, **ended) -> tuple[Log, str]:
    g = Log()
    g.task("F-1", "f.py")
    g.claim("lane-q", "F-1", T0, "f.py")
    g.beat("lane-q", "F-1", T0 + 60)
    if ended_at is not None:
        g.add("lane.ended", "F-1", "supervisor", ended_at, **ended)
    return g, "lane-q"


def _ended(klass: str, **kw) -> dict:
    return EN.build(lane="lane-q", item="F-1", status=quota_status(), **kw) | {"class": klass}


def test_lanes_state_shows_the_class_not_reason_unknown():
    g, _ = _stopped_lane(ended_at=T0 + 70, **_ended("quota_limit"))
    now = T0 + 5000
    st_, cfg, plan = build_inputs(g.events, now)
    (ln,) = LN.build(g.events, st_, cfg, now, plan)
    assert ln.state == S.STOPPED_UNKNOWN and ln.end_class == "quota_limit"
    assert ln.end_reset == "at 17"
    text = LN.render_ledger([ln], now)
    assert "stopped (quota_limit)" in text and "reason unknown" not in text
    assert "resets at 17" in text or "at 17" in text


def test_a_record_older_than_the_last_heartbeat_belongs_to_an_earlier_run():
    g, _ = _stopped_lane(ended_at=T0 - 500, **_ended("auth"))
    now = T0 + 5000
    st_, cfg, plan = build_inputs(g.events, now)
    (ln,) = LN.build(g.events, st_, cfg, now, plan)
    assert ln.end_class == "" and "stopped (exit derived)" in LN.render_ledger([ln], now)


@pytest.mark.parametrize("klass", [c for c in EN.CLASSES if c != "ok"])
def test_advise_maps_every_class_to_a_move(klass):
    g, lane = _stopped_lane(ended_at=T0 + 70, **_ended(klass))
    now = T0 + 5000
    st_, cfg, plan = build_inputs(g.events, now)
    (ln,) = LN.build(g.events, st_, cfg, now, plan)
    (move,) = LN.advise([ln], None, max_moves=5)
    assert klass in move.text and move.kind == "resume" and lane in move.command
    if klass == "model_unavailable":
        assert "another model family" in move.text and "brief" in move.command
    if klass == "quota_limit":
        assert "at 17" in move.text


def test_swarm_metrics_prices_an_item_from_its_lane_ended_record():
    g = Log()
    g.task("A", "a.py")
    g.claim("a1", "A", T0, "a.py")
    g.add(
        "lane.ended", "A", "supervisor", T0 + 100, **_ended("ok") | {"item": "A", "cost_usd": 0.5}
    )
    g.complete("a1", "A", T0 + 3600)
    cfg = Config()
    cfg.metrics.min_samples = 1
    state = fold(list(g.events), strict=False)
    got = SM.baseline(g.events, state, cfg, T0 + 7200)["cost"]
    assert got["usd_total"] == 0.5 and got["usd_per_item"] == 0.5


def test_swarm_metrics_ignores_a_null_cost():
    g = Log()
    g.task("A", "a.py")
    g.claim("a1", "A", T0, "a.py")
    g.add(
        "lane.ended", "A", "supervisor", T0 + 100, **_ended("ok") | {"item": "A", "cost_usd": None}
    )
    g.complete("a1", "A", T0 + 3600)
    cfg = Config()
    cfg.metrics.min_samples = 1
    state = fold(list(g.events), strict=False)
    got = SM.baseline(g.events, state, cfg, T0 + 7200)["cost"]
    assert got["usd_total"] is None and got["usd_per_item"] is None


def test_the_ended_view_lists_records_newest_first_and_null_cost_prints_na():
    g, _ = _stopped_lane(ended_at=T0 + 70, **_ended("quota_limit"))
    g.add("lane.ended", "F-1", "supervisor", T0 + 80, **_ended("crash", usage=EN.Usage(0.1, None)))
    rows = EN.rows(g.events)
    assert [r["class"] for r in rows] == ["crash", "quota_limit"]
    text = LN.render_ended(rows)
    assert "0.1000" in text and "n/a" in text
    assert LN.render_ended([]) == "no lane run has ended on record"


def test_the_ended_view_is_a_lanes_view():
    assert "ended" in lane_views.VIEWS


def test_a_launched_lane_writes_its_end_record_once_from_the_driver():
    from ddflow.services.lanes import launch as LC
    from ddflow.services.lanes import launch_template as T

    lane = FakeLane(
        [("started", {"session": "s9"}), ("usage", {"cost": 0.3, "tokens": 10}), ("settled", {})]
    )
    h = lane.start(L.LaunchSpec(name="lane-z", argv=("x",)))
    seen = list(lane.events(h))
    tpl = T.Template(name="t", harness="kilo", route="r1", family="f", model="m1")
    run = LC.Launched(tpl, h, None, lane, "{}")
    sink = Sink()
    data = run.end_record(sink, Config(), lane="lane-z", item="X-1", events=seen)
    assert [(k, s) for k, s, _ in sink.calls] == [("lane.ended", "X-1")]
    assert data["class"] == "ok" and data["session"] == "s9" and data["cost_usd"] == 0.3
    assert (data["harness"], data["route"], data["model"]) == ("kilo", "r1", "m1")


def test_an_own_exit_with_no_code_is_unchecked_not_a_crash():
    assert EN.classify(st("exited")) == "unchecked"


def test_the_ended_table_prints_tokens_and_a_bare_limit_without_none():
    row = {
        "lane": "l", "item": "X", "class": "ok", "exit_code": 0, "exit_meaning": "",
        "limit": "", "reset": "", "tokens": {"total": 1500}, "cost_usd": 0.2,
    }  # fmt: skip
    text = LN.render_ended([row, {**row, "tokens": {"input": 5}, "limit": "x", "reset": ""}])
    assert "1500" in text and "None" not in text


def test_a_stopped_session_end_also_takes_the_class():
    g = Log()
    g.task("F-1", "f.py")
    g.session("lane-q", "s1", T0, ended=T0 + 100, tool="kilo", model="m")
    g.claim("lane-q", "F-1", T0 - 50, "f.py")
    g.beat("lane-q", "F-1", T0 + 10)
    g.add("lane.ended", "F-1", "supervisor", T0 + 120, **_ended("quota_limit"))
    now = T0 + 200
    st_, cfg, plan = build_inputs(g.events, now)
    (ln,) = LN.build(g.events, st_, cfg, now, plan)
    assert ln.state == S.STOPPED_ENDED and ln.end_class == "quota_limit"
    assert "stopped (quota_limit, item unfinished)" in LN.render_ledger([ln], now)


def test_a_record_with_no_limit_or_meaning_prints_dashes_not_none():
    g = Log()
    g.add("lane.ended", "X", "supervisor", T0, lane="l", item="X", **{"class": "ok"})
    (row,) = EN.rows(g.events)
    assert row["limit"] == "" and row["exit_meaning"] == "" and row["exit_code"] is None
    text = LN.render_ended([row])
    assert "None" not in text


def test_a_malformed_record_is_skipped_not_printed():
    g = Log()
    g.add("lane.ended", "X", "sup", T0, lane=["l"], **{"class": "ok"})
    g.add("lane.ended", "X", "sup", T0 + 1, lane="l", **{"class": ["ok"]})
    g.add("lane.ended", "X", "sup", T0 + 2)
    assert EN.rows(g.events) == [] and EN.ended_by_lane(g.events) == {}
