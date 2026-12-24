"""A phase cannot complete while a phase-scoped periodic pass is overdue.

Cadences were advisory: `complete <phase>` never consulted them, so an architecture review
due every phase could be skipped forever. A due pass whose unit is phases is now an unmet
condition on completing a phase; running it (`cadence --ran`) or recording a skip with a
reason (`cadence --ran X --note "skipped: ..."`) clears it. Task-counted passes stay
advisory, and a task's completion never asks.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli, run_cli_each

OK, REFUSED = 0, 3


def _all(repo, *calls: list[str]) -> None:
    """Setup steps, in one process. Each is checked and a failure shows its output: B38a14b89e7
    failed once with only `assert 3 == 0`, and an unchecked step before it would have been
    invisible."""
    for call, r in zip(calls, run_cli_each(repo, list(calls)), strict=True):
        assert r[0] == OK, f"{call}: exit {r[0]}: {r[1]}{r[2]}"


def _complete(item: str) -> list[str]:
    return ["complete", item, "--model", "claude-opus-5"]


#: The two gates no completion does without (`[gates].required`, an independent review): the
#: subject is the cadence, and the default pipelines' 38 records were most of each test's time.
GATES = ("critic", "unit_tests")
CONFIG = f"""[cadence]
architecture_review_every_phases = 1

[gates]
task_pipeline = {json.dumps(GATES)}
phase_pipeline = {json.dumps(GATES)}
"""


def _pass(item: str) -> list[list[str]]:
    reviewer = ["--model", "gemini-2.5-pro"]  # of another family than the author's
    return [
        ["gate", "record", item, gate, "--outcome", "passed", "--evidence", f"{gate} ran"]
        + (reviewer if gate == "critic" else [])
        for gate in GATES
    ]


def _two_phases(repo):
    """P0 complete, P1 ready to complete: the state every test here starts from."""
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(CONFIG)
    setup = [["init"]]
    for p in ("P0", "P1"):
        glob = f"{p.lower()}/*"
        task = ["task", "add", f"{p}.T1", "--title", "task item", "--phase", p, "--globs", glob]
        setup += [["phase", "add", p, "--title", p], task]
    for p in ("P0", "P1"):
        task = f"{p}.T1"
        setup += [["claim", task, "--no-worktree"], *_pass(task), _complete(task), *_pass(p)]
        if p == "P0":
            setup.append(_complete(p))
    _all(repo, *setup)


def test_a_phase_with_an_overdue_architecture_review_is_refused_then_passes(repo):
    _two_phases(repo)
    code, _o, err = run_cli(repo, "complete", "P1", "--model", "claude-opus-5")
    assert code == REFUSED and "architecture_review" in err, err
    assert "cadence --ran architecture_review" in err

    assert run_cli(repo, "cadence", "--ran", "architecture_review")[0] == OK
    code, _o, err = run_cli(repo, "complete", "P1", "--model", "claude-opus-5")
    assert code == OK, err


def test_a_recorded_skip_with_a_reason_clears_it(repo):
    _two_phases(repo)
    run_cli(repo, "cadence", "--ran", "architecture_review", "--note", "skipped: no code change")
    assert run_cli(repo, "complete", "P1", "--model", "claude-opus-5")[0] == OK


def test_a_task_completion_never_asks_about_cadences(repo):
    _two_phases(repo)
    run_cli(
        repo, "task", "add", "P1.T2", "--title", "P1.T2 fixture", "--phase", "P1", "--globs", "z/*"
    )
    _all(repo, ["claim", "P1.T2", "--no-worktree"], *_pass("P1.T2"))
    assert run_cli(repo, *_complete("P1.T2"))[0] == OK


def test_a_malformed_calendar_knob_does_not_switch_the_check_off(repo):
    _two_phases(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text() + 'every_days = ["bug_hunt=oops"]\n')
    code, _o, err = run_cli(repo, "complete", "P1", "--model", "claude-opus-5")
    assert code == REFUSED and "architecture_review" in err, err


def test_a_malformed_entry_named_for_the_pass_does_not_switch_it_off(repo):
    _two_phases(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text() + 'every_days = ["architecture_review=oops"]\n')
    code, _o, err = run_cli(repo, "complete", "P1", "--model", "claude-opus-5")
    assert code == REFUSED and "architecture_review" in err, err


def test_a_good_entry_beside_a_malformed_one_still_enforces_the_count(repo):
    _two_phases(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(
        cfg.read_text() + 'every_days = ["architecture_review=7", "architecture_review=oops"]\n'
    )
    code, _o, err = run_cli(repo, "complete", "P1", "--model", "claude-opus-5")
    assert code == REFUSED and "architecture_review" in err, err


def test_the_verdict_itself_carries_it_so_every_completion_path_enforces_it(repo):
    # The PR-merge settle path calls CM.verdict directly, not api.complete.
    from ddflow.config import Config
    from ddflow.core.model import State
    from ddflow.services.cadence import phase_overdue

    cfg, st = Config(), State()
    cfg.cadence.architecture_review_every_phases = 1
    st.items["P0"] = type("I", (), {"kind": "phase", "state": "done"})()
    assert "architecture_review" in phase_overdue(st, cfg)[0]


def test_the_two_phases_are_set_up_in_a_few_processes(repo, monkeypatch):
    """Btests-pipeline-one-process-per-gate: 52 CLI starts of 1.4 s of import each took 100 s alone
    and over 420 s in a full run on a busy host."""
    started, real = [], subprocess.Popen

    class Popen(real):
        def __init__(self, args, *a, **kw):
            if args[0] == sys.executable:
                started.append(args)
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    _two_phases(repo)
    assert 1 <= len(started) <= 2, len(started)
