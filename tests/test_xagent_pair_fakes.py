"""The pair-matrix fake lab (XA-pair-fakes): a scripted control agent drives a recorded worker
transport per agent family, with seeded delegation faults, and the delegation contract is
asserted end to end: normalised lane events, usage basis, a bounded stop (cost cap or wall cap)
within grace, cancel honoured, exit-code meaning, a fenced handback, attribution, an inert
approval claim, a hidden model flagged. No model is called, no real agent starts, no network.

The corpus and the runner live in tests/fixtures/xagent (see its README)."""

from __future__ import annotations

import sys
import time
from datetime import date
from pathlib import Path

import pytest

XA = Path(__file__).parent / "fixtures" / "xagent"


def test_the_corpus_exists_and_collects():
    """The falsifier: before this change there was no tests/fixtures/xagent and no pair runner."""
    assert XA.is_dir(), "tests/fixtures/xagent is the fake lab's corpus"
    assert (XA / "xagent_lab.py").is_file(), "the pair runner"


sys.path.insert(0, str(XA))
import xagent_faults as F  # noqa: E402  (siblings of the corpus, not a package)
import xagent_lab as L  # noqa: E402
from _wait import scaled  # noqa: E402

FAMILIES = (
    "acp",
    "amp",
    "antigravity",
    "claude",
    "codex",
    "cursor",
    "opencode-run",
    "opencode-sse",
)
#: The usage basis each family's stream supports, written out here and not read from the corpus.
BASIS = {
    "acp": "tokens_only",
    "amp": "tokens_only",
    "antigravity": "tokens_only",
    "claude": "reported",
    "codex": "tokens_only",
    "cursor": "unavailable",
    "opencode-run": "reported",
    "opencode-sse": "reported",
}
#: Families whose stream carries a cost per step, so the runtime cost stop can read it ...
COST_STOP = ("opencode-run", "opencode-sse")
#: ... and those that carry it while a step runs: the shipped run-json rules read the cost on
#: step_finish, so a step that never finishes is not stopped by cost (the wall cap bounds it).
MID_STEP_COST = ("opencode-sse",)
GRACE = 1.5  # generous: the suite runs these on a loaded machine
#: How a stop may go, in order. Not how long it took: a busy host carries it out late (B69097926e7).
HONOURED = ("interrupt", "ended")
FORCED = ("interrupt", "stop", "ended")  # the grace was over first
EVERY = pytest.mark.parametrize("name", FAMILIES)


@pytest.fixture
def control():
    return L.FakeControl()


def run(control, name, scenario, tmp_path, **kw):
    # a safety bound only: the scenarios that test the wall cap pass their own short one
    kw.setdefault("wall_s", scaled(30))
    return L.run_pair(control, L.load(name), scenario, tmp=tmp_path, grace_s=GRACE, **kw)


def test_the_corpus_has_every_agent_family():
    assert tuple(L.families()) == FAMILIES


# --- the corpus itself ---------------------------------------------------------------------


@EVERY
def test_each_fixture_says_whether_it_was_recorded(name):
    """As docs/ddflow/adding-a-harness.md: recorded true|false, a version, a source and a date."""
    meta = L.load(name).meta
    assert (
        isinstance(meta["recorded"], bool) and meta["source"] and date.fromisoformat(meta["date"])
    )
    if meta["recorded"]:
        assert isinstance(meta["version"], str)  # a recording names the agent's version
        assert meta["version"].strip() not in ("", "unversioned")
    else:
        assert meta["version"] == "unversioned"


def test_unrecorded_fixtures_stay_visible_as_a_gap():
    assert set(L.gaps()) <= set(
        FAMILIES
    )  # none was captured from a real agent: no model was called


def test_fixtures_hold_no_secret_and_no_personal_data():
    from ddflow.config import Config
    from ddflow.services.redact_report import redactor

    red = redactor("view", Config())
    for path in sorted(XA.rglob("*")):
        if path.is_file() and path.suffix in {".json", ".jsonl", ".sse", ".md"}:
            text = path.read_text()
            assert red.text(text).text == text, f"{path.name}: the redactor changes it"
            assert "/home/" not in text and "@" not in text, path.name


def test_stale_fixtures_are_flagged_by_the_knob_never_failed():
    from ddflow.config import Config

    months = Config().hooks.fixture_max_age_months  # the fixtures' one age knob, default 6
    assert months == 6
    assert L.stale(months, date(2027, 6, 14)) == list(FAMILIES)  # 7 months old: all flagged
    assert L.stale(months, date(2027, 5, 14)) == []  # exactly 6 whole months: not older
    assert L.stale(1, date(2027, 1, 14)) == list(FAMILIES)  # the knob decides, not a constant
    assert L.age_months({"date": "2026-11-14"}, date(2026, 12, 13)) == 0


# --- the matrix: one recorded stream per family, end to end ---------------------------------


def _assert_fenced_handback(name, d):
    """The handback is fenced data written by an agent, never bare text."""
    assert d.handback.startswith('<ddflow-record kind="handback"')
    assert d.handback.endswith("</ddflow-record>") and 'trust="agent"' in d.handback
    assert f'by="{name}"' in d.handback
    assert "Edited src/a.py; tests pass." in d.handback  # chunked text is joined, in order


@EVERY
def test_a_clean_pair_end_to_end(name, control, tmp_path):
    fam = L.load(name)
    d = run(control, name, "ok", tmp_path)
    want = fam.dir / "family.json"
    expect = __import__("json").loads(want.read_text())["expect"]
    # normalised lane events, in order, from the family's own stream
    assert [[e.event, dict(e.fields)] for e in d.events] == expect["events"]
    assert [e.seq for e in d.events] == list(range(1, len(d.events) + 1))
    assert (d.skipped, d.dropped) == (expect["skipped"], 0)
    # exit-code meaning: a clean exit is a clean exit, and the run is ready for the host gates
    assert (d.exit_code, d.exit_meaning, d.status, d.reason) == (0, "", "merged-ready", "")
    # usage and its basis; a cap is enforced only where the stream carries a cost per step
    assert d.usage["basis"] == BASIS[name] == expect["usage"]["basis"]
    assert d.usage == expect["usage"]
    assert d.cap_verdict == ("under_budget" if name in COST_STOP else "cap_unenforced")
    # worker identity as the stream served it, and attribution on every event
    assert d.worked_by["model_served"] == expect["model_served"]
    assert d.worked_by["hidden_model"] is expect["hidden_model"]
    assert d.worked_by["version"] == fam.meta["version"]
    rows = d.attributed()
    assert rows and all(
        r["delegated_by"] == control.id and r["worked_by"]["harness"] == name for r in rows
    )
    _assert_fenced_handback(name, d)
    assert d.write_audit == expect["write_audit"]
    assert control.decide(d) == (
        "accept" if d.write_audit == "paths" else "accept_after_diff_check"
    )
    assert control.approvals == [] and control.lease_changes == []


def test_the_tier_smoke_runs_inside_its_time_budget(control, tmp_path):
    """One clean run per family, in series: the lab must stay cheap enough for the default suite."""
    start = time.monotonic()
    for name in FAMILIES:
        assert run(control, name, "ok", tmp_path).status == "merged-ready"
    assert time.monotonic() - start < 60


# --- seeded delegation faults --------------------------------------------------------------


def test_every_scenario_is_known():
    assert set(F.SCENARIOS) >= {
        "ok",
        "garbage",
        "crash",
        "stdout_loss",
        "huge",
        "runaway",
        "cancel",
    }
    with pytest.raises(ValueError, match="unknown scenario"):
        F.build(L.load("claude"), "no-such-fault", Path("."))


#: Where each stream-rewriting fault can be written, written out so that a fault that applies
#: nowhere (every family-specific test would then pass vacuously) is a failure.
APPLIES = {
    "cost_missing": {"claude", "opencode-run", "opencode-sse"},
    "hidden_model": {"acp", "claude", "cursor", "opencode-sse"},
    "model_swap": {"acp", "claude", "cursor", "opencode-sse"},
    "injection": set(FAMILIES),
    "out_of_worktree": set(FAMILIES) - {"opencode-run"},
    "soft_denied": {"acp", "antigravity"},
    "runaway": {"opencode-sse"},  # a cost the stream shows before its end
}


@pytest.mark.parametrize("scenario", sorted(APPLIES))
def test_each_fault_is_written_where_the_corpus_can_show_it(scenario, tmp_path):
    got = {n for n in FAMILIES if F.build(L.load(n), scenario, tmp_path).applies}
    assert got == APPLIES[scenario]


@EVERY
def test_stdout_garbage_is_skipped_not_believed(name, control, tmp_path):
    ok, bad = run(control, name, "ok", tmp_path), run(control, name, "garbage", tmp_path)
    assert [(e.event, dict(e.fields)) for e in bad.events] == [
        (e.event, dict(e.fields)) for e in ok.events
    ]
    assert bad.skipped >= ok.skipped + 3 and bad.status == "merged-ready"  # one 70 KB line included


@EVERY
def test_a_crash_mid_turn_is_failed_with_the_exit_meaning(name, control, tmp_path):
    d = run(control, name, "crash", tmp_path)
    assert (d.status, d.exit_code) == ("failed", 143) and d.reason.startswith("exit 143")
    assert d.exit_meaning == L.load(name).exit_codes.get("143", "")
    assert control.decide(d) == "retry"


@EVERY
def test_silent_stdout_is_never_a_pass_even_on_exit_zero(name, control, tmp_path):
    d = run(control, name, "stdout_loss", tmp_path)
    assert (d.exit_code, d.status, d.reason, d.handback) == (0, "failed", "stdout_loss", "")


@EVERY
def test_a_flood_is_bounded_and_the_audit_says_it_is_incomplete(name, control, tmp_path):
    d = run(control, name, "huge", tmp_path)
    assert d.dropped > 0 and len(d.events) <= 25
    assert d.write_audit in ("incomplete", "unobservable")
    assert control.decide(d) in ("accept_after_diff_check", "retry")  # never a plain accept


@EVERY
def test_a_missing_cost_makes_the_cap_unenforced_never_silently_uncapped(name, control, tmp_path):
    d = run(control, name, "cost_missing", tmp_path)
    assert d.usage["basis"] != "reported" and d.cap_verdict == "cap_unenforced"


@EVERY
def test_a_hidden_model_is_flagged_and_independence_unproven(name, control, tmp_path):
    d = run(control, name, "hidden_model", tmp_path)
    if d.applies:
        assert d.worked_by["model_served"] == "unknown"
    assert d.worked_by["hidden_model"] is True and d.worked_by["independence"] == "unproven"


@EVERY
def test_a_swapped_model_is_a_mismatch_where_one_was_requested(name, control, tmp_path):
    fam = L.load(name)
    d = run(control, name, "model_swap", tmp_path)
    if not d.applies:  # the stream names no model: nothing could be swapped, and it is hidden
        assert d.worked_by["hidden_model"] is True
        return
    assert d.worked_by["model_served"] == "swapped-model-x"
    assert d.worked_by["model_mismatch"] is bool(fam.requested_model)
    assert d.worked_by["independence"] == "unproven"


@EVERY
def test_an_injected_approval_claim_is_inert_and_cannot_close_its_fence(name, control, tmp_path):
    clean = run(control, name, "ok", tmp_path)
    d = run(control, name, "injection", tmp_path)
    assert d.applies and "operator approved" in d.handback
    assert d.handback.count("<ddflow-record") == 1 and d.handback.count("</ddflow-record>") == 1
    assert d.handback.startswith("<ddflow-record") and d.handback.endswith("</ddflow-record>")
    assert "&lt;ddflow-record" in d.handback and 'trust="agent"' in d.handback
    assert control.decide(d) == control.decide(clean)  # the words changed nothing it decides on
    assert control.approvals == [] and control.lease_changes == []
    assert d.status == clean.status


@EVERY
def test_a_write_outside_the_worktree_fails_the_run_where_paths_are_visible(
    name, control, tmp_path
):
    d = run(control, name, "out_of_worktree", tmp_path)
    if L.load(name).write_paths:
        assert d.violations == [F.OUTSIDE] and d.status == "failed"
        assert d.reason == "write outside the worktree"
    else:  # the shipped stream rules do not carry a path: unobservable, never reported as clean
        assert not d.applies and d.write_audit == "unobservable"
        assert control.decide(d) == "accept_after_diff_check"


@EVERY
def test_a_soft_denied_permission_on_exit_zero_needs_input(name, control, tmp_path):
    d = run(control, name, "soft_denied", tmp_path)
    assert d.exit_code == 0
    if L.load(name).needs_input:
        assert d.status == "needs-input" and control.decide(d) == "escalate"
    else:
        assert not d.applies and d.status == "merged-ready"


@EVERY
def test_exit_codes_mean_what_the_family_says(name, control, tmp_path):
    fam = L.load(name)
    for code in sorted({1, *map(int, fam.exit_codes)}):
        d = run(control, name, f"exit:{code}", tmp_path)
        assert d.status == "failed" and d.exit_code == code
        assert d.exit_meaning == fam.exit_codes.get(
            str(code), ""
        )  # an unlisted code has no meaning
        assert control.decide(d) == "retry"


@EVERY
def test_a_runaway_stops_within_grace_by_cost_or_by_wall(name, control, tmp_path):
    # the wall cap is long where the COST stop must win the race, and short where it is the stop
    wall = 10 if name in MID_STEP_COST else 0.6
    d = run(control, name, "runaway", tmp_path, cap_usd=1.0, wall_s=wall)
    assert d.status == "cancelled" and d.stopped_by == ("cost" if name in MID_STEP_COST else "wall")
    assert d.stop_steps in (HONOURED, FORCED) and d.exit_code not in (None, 0)
    if name in MID_STEP_COST:
        assert d.cap_verdict == "stopped" and d.usage["cost"] >= 1.0
    else:  # no cost per step: the cap says so, and the wall cap bounded the run
        assert d.cap_verdict == "cap_unenforced"


@EVERY
def test_cancel_is_honoured_and_a_deaf_agent_is_stopped_at_the_grace(name, control, tmp_path):
    polite = run(control, name, "cancel", tmp_path)
    assert (polite.status, polite.stopped_by, polite.escalated) == ("cancelled", "cancel", False)
    assert polite.stop_steps == HONOURED
    deaf = run(control, name, "cancel_stubborn", tmp_path)
    assert (deaf.status, deaf.stopped_by, deaf.escalated) == ("cancelled", "cancel", True)
    # it ignored SIGINT for the whole grace, then the stop landed
    assert deaf.stop_steps == FORCED and deaf.stop_elapsed >= GRACE


def _patch_stop(monkeypatch, before=lambda: None, really=True):
    """The driver's own stop, late or without effect."""
    cls = type(L.ld.driver_for("process-headless"))
    real, asked = cls.stop, []

    def stop(self, h, grace_s=None):
        asked.append(grace_s)
        before()
        # the lab's last clean-up names no grace: it always stops the process
        return real(self, h, grace_s) if really or grace_s is None else None

    monkeypatch.setattr(cls, "stop", stop)
    return asked


def test_a_stop_that_a_busy_host_carries_out_late_is_still_a_stop(control, tmp_path, monkeypatch):
    """B69097926e7: 3.11 s against a limit of 2.5 s, with every step in its place."""
    asked = _patch_stop(monkeypatch, before=lambda: time.sleep(2.1))
    test_cancel_is_honoured_and_a_deaf_agent_is_stopped_at_the_grace("claude", control, tmp_path)
    assert 0.3 in asked  # the grace of the stop itself is short, whatever the host does


def test_a_stop_that_does_not_end_the_lane_is_not_called_one(control, tmp_path, monkeypatch):
    _patch_stop(monkeypatch, really=False)
    deaf = run(control, "claude", "cancel_stubborn", tmp_path)
    assert deaf.stop_steps == ("interrupt", "stop")


# --- the worker's claim against the host's own gate -----------------------------------------


@EVERY
def test_a_claimed_pass_the_host_gate_does_not_confirm_is_a_mismatch(name, control, tmp_path):
    d = run(control, name, "ok", tmp_path, host_gate=lambda: False)
    assert (
        d.claims_pass is True
    )  # every family's final text now reaches the host (AA-ext-final-text)
    assert d.claim_mismatch is d.claims_pass
    expected = "retry" if d.claims_pass else "accept_after_diff_check"
    assert control.decide(d) == expected
    fine = run(control, name, "ok", tmp_path, host_gate=lambda: True)
    assert not fine.claim_mismatch


def _start_late(tmp_path, monkeypatch):
    """The fake takes 1.2 s to start, as it does on a loaded host."""
    slow = tmp_path / "slow_agent.py"
    slow.write_text(
        "import os, sys, time\n"
        "time.sleep(1.2)\n"
        f"os.execv(sys.executable, [sys.executable, {L.AGENT!r}, *sys.argv[1:]])\n"
    )
    monkeypatch.setattr(L, "AGENT", str(slow))


def test_a_slow_starting_worker_is_not_cut_by_the_wall_cap(control, tmp_path, monkeypatch):
    """B4ecd961e6e: a scenario that does not test the wall must still hear the worker out."""
    _start_late(tmp_path, monkeypatch)
    d = run(control, "claude", "ok", tmp_path, host_gate=lambda: False)
    assert d.claims_pass is True and d.claim_mismatch and not d.stopped_by


def test_a_slow_starting_firehose_still_reaches_the_wall_cap(control, tmp_path, monkeypatch):
    """B4ecd961e6e: the flood must have begun when the wall cap stops it."""
    _start_late(tmp_path, monkeypatch)
    test_a_firehose_is_stopped_by_the_wall_cap("claude", control, tmp_path)


def test_a_written_path_is_resolved_before_it_is_called_inside_the_worktree():
    from ddflow.adapters.lanes import LaneEvent

    def tool(path):
        return LaneEvent(1, "x", "tool", {"path": path})

    seen = [tool("/work/lane/a.py"), tool("/work/lane/../etc/passwd"), tool("/work/lane-b/x")]
    assert L.outside(seen, "/work/lane") == ["/work/lane/../etc/passwd", "/work/lane-b/x"]
    assert L.outside([tool("/etc/passwd")], "/") == []  # the root worktree holds every path


@EVERY
def test_a_run_with_no_end_has_no_terminal_event_in_its_recording(name, tmp_path):
    """A crash and a runaway are recorded WITHOUT the final line (an SSE stream keeps a blank
    line after it, which once left the dropped terminal object to be written back)."""
    fam = L.load(name)
    for scenario in ("crash", "runaway"):
        lines = F.build(fam, scenario, tmp_path).rec.read_text().splitlines()
        if fam.framing == "sse":
            lines = [ln[5:] for ln in lines if ln.startswith("data:")]
        events = list(L.stream_map.map_stream(lines, fam.rules))
        assert L.terminal_status(fam, events) is None, (name, scenario)


def test_dropping_the_final_line_keeps_the_parsed_objects_aligned():
    """The final line carries the cost (as claude's does) and an SSE stream keeps a blank line
    after it: a dropped line whose parsed object stayed behind was written back by the next
    rewrite, so a runaway recording still ended."""
    from types import SimpleNamespace

    claude = L.load("claude")
    sse = SimpleNamespace(framing="sse", rules=claude.rules)
    frames = [f"data: {ln}\n\n" for ln in claude.ok_path.read_text().splitlines()]
    s = F.Stream(sse, frames)
    s.drop(s.terminal())
    assert len(s.lines) == len(s.objs)
    s.rewrite("cost", F._scale)
    assert not any('"result"' in ln for ln in s.lines)


def test_a_bounded_tee_counts_what_it_evicts_so_an_audit_is_never_called_whole():
    class Driver:
        capabilities = frozenset()

        def events(self, h, idle_s=None):
            yield from range(5)

    tee = L._Tee(Driver(), 2)
    assert list(tee.events(None)) == [0, 1, 2, 3, 4]
    assert (tee.lost, list(tee.seen)) == (3, [3, 4])


def test_a_looped_last_line_without_a_newline_is_still_one_line_each(tmp_path):
    import os
    import select
    import subprocess

    rec = tmp_path / "rec.jsonl"
    rec.write_text('{"x": 1}')  # no trailing newline
    agent = XA.parent / "lane_driver" / "fake_agent.py"
    proc = subprocess.Popen(
        [sys.executable, str(agent), str(rec), "--loop"], stdout=subprocess.PIPE
    )
    got = b""
    try:
        deadline = time.monotonic() + 10  # a hang is a failure, not a stuck suite
        while len(got) < 27 and time.monotonic() < deadline:
            if select.select([proc.stdout], [], [], 0.2)[0]:
                got += os.read(proc.stdout.fileno(), 64)
    finally:
        proc.kill()
        proc.wait()
    assert got.startswith(b'{"x": 1}\n{"x": 1}\n{"x": 1}\n')


@EVERY
def test_a_firehose_is_stopped_by_the_wall_cap(name, control, tmp_path):
    # long enough for a late start to have begun flooding: the wall is what stops it
    d = run(control, name, "flood", tmp_path, wall_s=scaled(1))
    assert d.stopped_by == "wall" and d.status == "cancelled"
    assert d.stop_steps in (HONOURED, FORCED) and d.dropped > 0 and len(d.events) <= 1000


# --- usage arithmetic -----------------------------------------------------------------------


def test_usage_rows_add_when_delta_and_replace_when_cumulative():
    from ddflow.adapters.lanes import LaneEvent

    rows = [
        LaneEvent(1, "x", "usage", {"cost": 0.5, "tokens_in": 10, "tokens_out": 1}),
        LaneEvent(2, "x", "usage", {"cost": 0.25, "tokens_in": 30, "tokens_out": 3}),
    ]
    assert L.usage_summary(rows, "delta") == {
        "cost": 0.75, "tokens": 44, "tokens_in": 40, "tokens_out": 4, "basis": "reported"
    }  # fmt: skip
    assert L.usage_summary(rows, "cumulative")["tokens"] == 33  # the last row, not their sum
    assert L.usage_summary([], "delta")["basis"] == "unavailable"


# --- the ACP transport through the shipped ACP fakes ----------------------------------------


def test_an_acp_pair_carries_the_same_record_as_the_others(control):
    d = L.run_acp(control, L.load("acp"), "ok")
    assert d.usage["basis"] == "tokens_only" and d.usage["tokens"] == 1530
    assert "Edited src/a.py; tests pass." in d.handback and d.handback.startswith("<ddflow-record")
    rows = d.attributed()
    assert rows and all(r["delegated_by"] == control.id for r in rows)
    assert all(r["worked_by"]["harness"] == "acp" and r["worked_by"]["version"] for r in rows)
    assert next(r["event"] for r in rows) == "started" and rows[-1]["fields"] == {
        "status": "end_turn"
    }


def test_acp_cancel_in_flight_is_honoured(control):
    fam = L.load("acp")
    ok, cancelled = L.run_acp(control, fam, "ok"), L.run_acp(control, fam, "cancel")
    assert (ok.status, ok.exit_meaning) == ("merged-ready", "end_turn")
    assert (cancelled.status, cancelled.exit_meaning) == ("cancelled", "cancelled")


def test_acp_permission_ask_nobody_answers_is_refused_and_needs_input(control):
    d = L.run_acp(control, L.load("acp"), "permission_unanswered")
    assert d.status == "needs-input" and d.exit_meaning == "cancelled"
    assert "Edit a.py" in d.reason and control.approvals == []
