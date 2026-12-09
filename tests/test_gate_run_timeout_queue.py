"""B83c7a5eb50: the wrapping `gate run ... ci` timeout counts the time `ddflow ci run` spends
queued for the host suite lock, so a run that queued near its limit was killed (3600s) before
it ever started, and `[ci].suite_wait_s`/`DDFLOW_CI_SUITE_WAIT_S` was unreachable past the gate's
own timeout. `ddflow ci run` separates its queue wait from its run budget itself (B4f35548c0a),
so the gate that wraps it must add `[ci].suite_wait_s` to the run budget it enforces: the queue
time never comes off the run's budget."""

from __future__ import annotations

import pytest

from ddflow.config import Config
from ddflow.services import cmdrunner
from ddflow.services.gates import runner as R
from ddflow.services.gates.defs import GateDef


def _captured_timeout(
    tmp_path,
    monkeypatch,
    *,
    gate: GateDef,
    suite_wait_s: int,
    log_host: str = "",
    nested_caller: str = "",
    details: bool = False,
):
    cfg = Config()
    cfg.ci.suite_wait_s = suite_wait_s
    seen: dict[str, float | str] = {}

    def fake_run(self, declared, **kw):
        seen.update(
            timeout_s=kw["timeout_s"],
            line=declared.line,
            agent=kw["env"].get("DDFLOW_AGENT", "unset"),
        )
        return cmdrunner.CommandRun("ran", declared.line, code=0, elapsed_s=0.0)

    monkeypatch.setattr(cmdrunner.CommandRunner, "run", fake_run)
    outcome, ev = R.run_command_gate(
        gate, tmp_path, cfg=cfg, log_host=log_host, nested_caller=nested_caller
    )
    if details:
        seen["configured"] = ev["command"]
    assert outcome == "passed"
    return seen if details else seen["timeout_s"]


def test_the_ci_gate_timeout_budget_does_not_count_the_suite_queue_wait(tmp_path, monkeypatch):
    gate = GateDef(id="ci", title="ci", command="ddflow ci run", timeout_s=3600)
    # 3600s run budget + the 900s queue wait the run may spend queued before it starts: the
    # queue time is separate from the budget, so the outer timeout must cover both.
    assert _captured_timeout(tmp_path, monkeypatch, gate=gate, suite_wait_s=900) == 4500


def test_a_queue_wait_is_added_to_whatever_the_run_budget_is(tmp_path, monkeypatch):
    gate = GateDef(id="ci", title="ci", command="ddflow ci run", timeout_s=120)
    assert _captured_timeout(tmp_path, monkeypatch, gate=gate, suite_wait_s=900) == 1020


def test_an_unlimited_ci_gate_timeout_stays_unlimited(tmp_path, monkeypatch):
    """The queue wait only extends a FINITE budget; a `0` (no timeout) must not become one."""
    gate = GateDef(id="ci", title="ci", command="ddflow ci run", timeout_s=0)
    assert _captured_timeout(tmp_path, monkeypatch, gate=gate, suite_wait_s=900) == 0


def test_a_negative_queue_wait_does_not_shrink_the_run_budget(tmp_path, monkeypatch):
    """`SL.hold` clamps [ci].suite_wait_s to 0 in the child; the wrap must match, not let a
    negative wait subtract from the run budget it is meant to extend."""
    gate = GateDef(id="ci", title="ci", command="ddflow ci run", timeout_s=3600)
    assert _captured_timeout(tmp_path, monkeypatch, gate=gate, suite_wait_s=-10) == 3600


def test_a_ci_command_that_does_not_queue_internally_is_not_extended(tmp_path, monkeypatch):
    """Only a `ddflow ci run` command queues for the suite lock inside itself; a custom ci
    command runs straight through, so its budget is untouched."""
    gate = GateDef(id="ci", title="ci", command="pytest", timeout_s=3600)
    assert _captured_timeout(tmp_path, monkeypatch, gate=gate, suite_wait_s=900) == 3600


def test_the_overridden_ci_run_timeout_is_extended_too(tmp_path, monkeypatch):
    """`gate run ... ci --timeout N` rewrites the command to `ddflow ci run --timeout N`; the
    wrapping budget is still the run budget plus the queue wait, not only N."""
    gate = GateDef(id="ci", title="ci", command="ddflow ci run --timeout 90", timeout_s=90)
    assert _captured_timeout(tmp_path, monkeypatch, gate=gate, suite_wait_s=900) == 990


@pytest.mark.parametrize(
    ("command", "bound"),
    [
        ("ddflow ci run", "ddflow --agent=lane-7 ci run"),
        ("ddflow --json ci run", "ddflow --agent=lane-7 --json ci run"),
        ("ddflow ci --json run", "ddflow --agent=lane-7 ci --json run"),
    ],
)
def test_b29b9b538f8_caller_binding_does_not_hide_the_nested_ci_from_timeout_budget(
    tmp_path, monkeypatch, command, bound
):
    gate = GateDef(id="ci", title="ci", command=command, timeout_s=3600)
    seen = _captured_timeout(
        tmp_path, monkeypatch, gate=gate, suite_wait_s=900, log_host="lane-7", details=True
    )
    assert seen == {
        "timeout_s": 4500,
        "line": bound,
        "agent": "unset",
        "configured": command,
    }


def test_nested_caller_is_distinct_from_output_log_provenance(tmp_path, monkeypatch):
    gate = GateDef(id="ci", title="ci", command="ddflow ci run", timeout_s=3600)
    seen = _captured_timeout(
        tmp_path,
        monkeypatch,
        gate=gate,
        suite_wait_s=900,
        log_host="operator-token",
        nested_caller="lane-7",
        details=True,
    )
    assert seen == {
        "timeout_s": 4500,
        "line": "ddflow --agent=lane-7 ci run",
        "agent": "unset",
        "configured": "ddflow ci run",
    }


def test_b29b9b538f8_global_nested_ci_does_not_take_the_outer_suite_lock(tmp_path, monkeypatch):
    def no_outer_lock(*args, **kwargs):
        raise AssertionError("nested CI must acquire the suite lock itself")

    monkeypatch.setattr(R.SL, "hold", no_outer_lock)
    gate = GateDef(id="unit_tests", title="unit", command="ddflow --json ci run", timeout_s=120)
    seen = _captured_timeout(
        tmp_path, monkeypatch, gate=gate, suite_wait_s=900, log_host="lane-7", details=True
    )
    assert seen == {
        "timeout_s": 1020,
        "line": "ddflow --agent=lane-7 --json ci run",
        "agent": "unset",
        "configured": "ddflow --json ci run",
    }


def test_single_quoted_nested_command_does_not_take_the_outer_suite_lock(tmp_path, monkeypatch):
    def no_outer_lock(*args, **kwargs):
        raise AssertionError("nested CI must acquire the suite lock itself")

    monkeypatch.setattr(R.SL, "hold", no_outer_lock)
    configured = "ddflow ci run --command 'pytest $(cat names)'"
    gate = GateDef(id="unit_tests", title="unit", command=configured, timeout_s=120)
    seen = _captured_timeout(
        tmp_path, monkeypatch, gate=gate, suite_wait_s=900, log_host="lane-7", details=True
    )
    assert seen == {
        "timeout_s": 1020,
        "line": "ddflow --agent=lane-7 ci run --command 'pytest $(cat names)'",
        "agent": "unset",
        "configured": configured,
    }


@pytest.mark.parametrize("comment", ["# $(date)", "# `date`"])
def test_comment_substitution_text_does_not_take_the_outer_suite_lock(
    tmp_path, monkeypatch, comment
):
    def no_outer_lock(*args, **kwargs):
        raise AssertionError("comments are not outer-shell command substitutions")

    monkeypatch.setattr(R.SL, "hold", no_outer_lock)
    configured = f"ddflow ci run {comment}"
    gate = GateDef(id="unit_tests", title="unit", command=configured, timeout_s=120)
    seen = _captured_timeout(
        tmp_path, monkeypatch, gate=gate, suite_wait_s=900, log_host="lane-7", details=True
    )
    assert seen == {
        "timeout_s": 1020,
        "line": f"ddflow --agent=lane-7 ci run {comment}",
        "agent": "unset",
        "configured": configured,
    }


def test_trailing_semicolon_does_not_take_the_outer_suite_lock(tmp_path, monkeypatch):
    def no_outer_lock(*args, **kwargs):
        raise AssertionError("a single trailing terminator is not compound composition")

    monkeypatch.setattr(R.SL, "hold", no_outer_lock)
    gate = GateDef(id="unit_tests", title="unit", command="ddflow ci run;", timeout_s=120)
    seen = _captured_timeout(
        tmp_path, monkeypatch, gate=gate, suite_wait_s=900, log_host="lane-7", details=True
    )
    assert seen == {
        "timeout_s": 1020,
        "line": "ddflow --agent=lane-7 ci run;",
        "agent": "unset",
        "configured": "ddflow ci run;",
    }


def test_compound_nested_ci_keeps_the_outer_suite_lock():
    gate = GateDef(id="unit_tests", command="ddflow ci run |tee out")
    assert R._runs_whole_suite(gate)
    assert not R._runs_nested_ci(gate.command)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
