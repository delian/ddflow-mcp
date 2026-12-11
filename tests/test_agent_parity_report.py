"""P-agent-parity.suite: the parity report grades evidence and run state apart, never says "passed".

FALSIFIER: a fake-run cell reads as proof against the real client, or a step resting on an
unverified row reads as known (the weakest-link grade cases fail)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ddflow.services import harnessreg as HR
from ddflow.views import parity as P

BASELINE = Path(__file__).with_name("agent_parity") / "baseline.json"


def test_every_step_rests_on_real_catalog_rows():
    assert P.unknown_rows() == []
    assert len(set(P.step_ids())) == len(P.STEPS) == 11


def test_a_step_is_as_strong_as_its_weakest_row():
    step = P.Step("s", "t", ("a", "b"))
    assert P.grade({"a": P.VERIFIED, "b": P.DOCS}, step) == P.DOCS
    assert P.grade({"a": P.VERIFIED, "b": P.UNVERIFIED}, step) == P.UNVERIFIED
    assert P.grade({"a": P.DOCS}, step) == P.UNVERIFIED  # a missing row is not known
    assert P.grade({"a": P.DOCS, "b": P.NONE}, step) == P.NONE
    assert P.grade({}, P.Step("e", "t", ())) == P.UNVERIFIED


def test_every_shipped_agent_has_every_cell_and_no_silence():
    rows = P.matrix()
    assert {r["agent"] for r in rows} == {h.id for h in HR.load()}
    for r in rows:
        assert set(r["cells"]) == set(P.step_ids())
        for c in r["cells"].values():
            assert c["evidence"] in (P.VERIFIED, P.DOCS, P.NONE, P.UNVERIFIED)
            assert c["run"] == P.NOT_RUN  # no runs given: nothing is claimed run


def test_a_run_state_of_passed_is_refused():
    h = HR.load()[0]
    with pytest.raises(ValueError, match="passed"):
        P.matrix([h], {h.id: {"claim": "passed"}})


def test_runs_fill_only_their_cells():
    h = HR.load()[0]
    (row,) = P.matrix([h], {h.id: {"claim": P.FAKE_RUN, "stop": P.FAILED}})
    assert row["cells"]["claim"]["run"] == P.FAKE_RUN
    assert row["cells"]["stop"]["run"] == P.FAILED
    others = {k: c["run"] for k, c in row["cells"].items() if k not in ("claim", "stop")}
    assert set(others.values()) == {P.NOT_RUN}
    assert P.ran([row])[h.id] == 1


def test_the_report_names_what_a_fake_run_is_not():
    h = HR.load()[0]
    text = P.render(P.matrix([h], {h.id: {"claim": P.FAKE_RUN}}))
    assert "fake-run" in text
    assert "NOT" in text and "passed against the real client" in text
    assert P.region(P.matrix()).startswith("<!-- ddflow:begin agent-parity sha=")


def test_the_score_only_moves_up():
    base = json.loads(BASELINE.read_text())["score"]
    now = {r["agent"]: r["score"] for r in P.matrix()}
    assert set(now) == set(base), (
        "a descriptor was added or removed: regenerate with agent-parity --write-baseline"
    )
    low = {a: (base[a], now[a]) for a in now if now[a] < base[a]}
    assert not low, f"parity score fell (baseline, now): {low}"


def test_the_script_renders_runs_and_refuses_an_unreadable_file(tmp_path):
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "agent-parity"
    runs = tmp_path / "runs.json"
    runs.write_text(json.dumps({"claude": {"claim": "fake-run"}}))
    ok = subprocess.run(
        [sys.executable, str(script), "--runs", str(runs)], capture_output=True, text=True
    )
    assert ok.returncode == 0 and "/ fake-run" in ok.stdout
    bad = subprocess.run(
        [sys.executable, str(script), "--runs", str(tmp_path / "none")],
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 2


def test_runs_naming_no_agent_or_step_are_refused():
    with pytest.raises(ValueError, match="no agent in this report"):
        P.matrix(runs={"nosuch": {"claim": "fake-run"}})
    with pytest.raises(ValueError, match="no scenario step"):
        P.matrix(runs={"claude": {"claime": "fake-run"}})


def test_the_script_reads_the_json_lines_the_scenario_writes(tmp_path):
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "agent-parity"
    lines = [
        {"agent": "claude", "step": "claim", "state": "fake-run"},
        {"agent": "kilo", "step": "stop", "state": "fake-run"},
        {"agent": "kilo", "step": "stop", "state": "failed"},
        {"agent": "kilo", "step": "stop", "state": "fake-run"},  # a later retry does not hide it
        {"agent": "kilo", "step": "claim", "state": "fake-run"},
        {"agent": "kilo", "step": "claim", "state": "not-run"},  # not-run is worse than fake-run
    ]
    runs = tmp_path / "runs.jsonl"
    runs.write_text("\n".join(json.dumps(r) for r in lines) + "\n")
    ok = subprocess.run(
        [sys.executable, str(script), "--runs", str(runs)], capture_output=True, text=True
    )
    assert ok.returncode == 0, ok.stderr
    kilo = next(ln for ln in ok.stdout.splitlines() if ln.startswith("| kilo "))
    assert "/ failed" in kilo and "/ not-run" in kilo  # the worst state wins
    assert "/ fake-run" not in kilo


def test_a_pretty_printed_runs_object_is_read_too(tmp_path):
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "agent-parity"
    runs = tmp_path / "runs.json"
    runs.write_text(json.dumps({"claude": {"claim": "fake-run"}}, indent=2))
    ok = subprocess.run(
        [sys.executable, str(script), "--runs", str(runs)], capture_output=True, text=True
    )
    assert ok.returncode == 0, ok.stderr


def test_runs_are_checked_against_an_explicit_harness_list_too():
    with pytest.raises(ValueError, match="passed"):
        P.matrix([], {"typo-agent": {"claim": "passed"}})
    with pytest.raises(ValueError, match="no agent in this report"):
        P.matrix([], {"typo-agent": {"claim": "fake-run"}})


def test_a_malformed_runs_record_is_exit_2_not_a_traceback(tmp_path):
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "agent-parity"
    for body in ('{"step": "claim", "state": "fake-run"}\n{"agent": "x"}', '[{"agent": "claude"}]'):
        runs = tmp_path / "runs.jsonl"
        runs.write_text(body)
        got = subprocess.run(
            [sys.executable, str(script), "--runs", str(runs)], capture_output=True, text=True
        )
        assert got.returncode == 2 and "Traceback" not in got.stderr, got.stderr


def _write_baseline(script, base, *extra):
    import subprocess
    import sys

    return subprocess.run(
        [sys.executable, str(script), "--write-baseline", "--baseline", str(base), *extra],
        capture_output=True,
        text=True,
    )


def test_the_baseline_is_never_lowered_or_shrunk_without_allow_drop(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "agent-parity"
    base = tmp_path / "baseline.json"
    now = {r["agent"]: r["score"] for r in P.matrix()}
    high = {**now, "claude": now["claude"] + 5}
    base.write_text(json.dumps({"score": high}))
    got = _write_baseline(script, base)
    assert got.returncode == 1 and "claude" in got.stderr
    assert json.loads(base.read_text())["score"] == high  # untouched
    base.write_text(json.dumps({"score": {**now, "removed-agent": 3}}))
    got = _write_baseline(script, base)
    assert got.returncode == 1 and "removed-agent" in got.stderr
    assert json.loads(base.read_text())["score"] == {**now, "removed-agent": 3}  # untouched too
    # --allow-drop accepts a removed agent, never a lowered score
    base.write_text(json.dumps({"score": {**high, "removed-agent": 3}}))
    assert _write_baseline(script, base, "--allow-drop").returncode == 1
    base.write_text(json.dumps({"score": {**now, "removed-agent": 3}}))
    assert _write_baseline(script, base, "--allow-drop").returncode == 0
    assert json.loads(base.read_text())["score"] == now


def test_an_unreadable_baseline_is_exit_2(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "agent-parity"
    base = tmp_path / "baseline.json"
    base.write_text("{ not json")
    got = _write_baseline(script, base)
    assert got.returncode == 2 and "Traceback" not in got.stderr, got.stderr


@pytest.mark.parametrize(
    "score",
    [None, {"claude": "7"}, {"claude": float("nan")}, {"claude": float("inf")}],
    ids=["null-score", "non-numeric-score", "nan-score", "infinite-score"],
)
def test_a_malformed_baseline_score_is_exit_2_not_a_traceback_bb3bba530bc(tmp_path, score):
    script = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "agent-parity"
    base = tmp_path / "baseline.json"
    base.write_text(json.dumps({"score": score}))
    got = _write_baseline(script, base)
    assert got.returncode == 2, got.stderr
    assert "Traceback" not in got.stderr, got.stderr
    assert "score" in got.stderr
