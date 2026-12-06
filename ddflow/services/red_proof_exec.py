"""How the standalone proof runs its command and reads what ran (split from `red_proof`).

The runner lifts a fail-fast it can; the command that RAN, not the one asked for, is judged, and
a failed run whose stop cannot be lifted is partial. Ports: the command-gate runner only.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from .gates import runner as G
from .gates import suite_shape as SS
from .gates.defs import GateDef

PASSED = "passed"
FAILED = "failed"
PARTIAL = "partial"
#: The id the run goes by. Not `unit_tests`: that id is result-cached by a key that leaves
#: documents out, and a proof must run on the content it is about.
GATE_ID = "merge_standalone"


def _ignores_paths(gdef: GateDef, tree: Path, runner: Any) -> bool:
    """Whether the command or the runner's config leaves tests out of the run: such a suite is
    narrowed, and the runner does not count what it ignored."""
    return runner.hides_paths(gdef.command, gdef.env, tree)


def _defers(chosen: Any, run: dict[str, Any], tree: Path, gdef: GateDef) -> bool:
    """Whether the whole suite the change could not narrow is left to the scheduled run: the
    deferral is on, named tests stand in for it, `[test_runner]` can read the suite later, and the
    command is a whole, path-visible suite (what `_run_suite` requires of it too): a narrowed one
    would settle the scheduled run's requests on a suite that never ran."""
    cfg, runner = run.get("cfg"), run.get("runner")
    return bool(
        cfg is not None
        and cfg.ci.full_suite_interval_s > 0
        and runner is not None
        and (chosen.own or chosen.covering)
        and SS._runs_whole_suite(replace(gdef, id=GATE_ID))
        and not _ignores_paths(gdef, tree, runner)
    )


def _masked(outcome: str, counts: dict[str, int]) -> bool:
    """A run said to pass whose own summary reports failures: the exit status was masked."""
    return outcome == PASSED and bool(counts.get(FAILED) or counts.get("error"))


def _execute(
    tree: Path, gdef: GateDef, command: str, run: dict[str, Any]
) -> tuple[str, dict[str, Any], str]:
    """``(outcome, evidence, whole output)`` of ``command`` run as the proof's gate."""
    seen: list[str] = []
    keep = run.get("keep_output")

    def capture(out: str) -> str:
        seen.append(out)
        return keep(out) if keep else ""

    # The runner lifts a fail-fast it can; one it cannot lift makes a failed run partial.
    asked_command = command
    lifted = run["runner"].lift_fail_fast(command, gdef.env)
    unlifted = lifted is None and run["runner"].stops_early(command)
    command, env = lifted if lifted is not None else (command, dict(gdef.env))
    outcome, ev = G.run_command_gate(
        replace(gdef, id=GATE_ID, command=command, env=env),
        tree,
        cfg=run["cfg"],
        keep_output=capture,
        on_tick=run.get("tick"),
        tick_s=run.get("tick_s", 0),
    )
    ev = {
        **ev,
        "executed_command": command,
        "asked_command": asked_command,
    }  # what ran, after the lift: it is judged, not the ask
    if unlifted and outcome == FAILED:
        outcome, ev = PARTIAL, {**ev, "reason": "the command stops at its first failure"}
    return outcome, ev, "".join(seen)


def _summary(runner: Any, output: str, ev: dict[str, Any]) -> str:
    """The runner's counts of ``output`` as a line `TC.counts_of` reads back (`3 passed`)."""
    found = runner.counts(output or str(ev.get("tail", "")))
    return ", ".join(f"{n} {k}" for k, n in found.items())


def _stopped(runner: Any, asked: str, ev: dict[str, Any]) -> bool:
    """Whether the run that executed may have stopped at its first failure: the command that RAN
    (after the lift) says so, or the one asked for did explicitly (`-x` stays asked)."""
    return runner.stops_early(str(ev.get("executed_command") or asked)) or runner.stops_explicitly(
        asked
    )


def _said(
    command: str, outcome: str, ev: dict[str, Any], runner: Any, output: str = ""
) -> dict[str, Any]:
    return {
        "result": outcome,
        "why": str(ev.get("reason", "")),
        "command": str(ev.get("executed_command") or command),
        "counts": _summary(runner, output, ev),
        "log": str(ev.get("output_log", "")),
    }
