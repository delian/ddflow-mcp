"""The `[smoke]` section: the seconds-long gate that runs before any full suite
(D-merge-smoke-gate-accepted-2026-11-11).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("smoke")
@dataclass
class SmokeConfig:
    """The smoke gate: an import probe, ruff, bandit and the item's own
    tests, within a budget of seconds."""

    enabled: bool = knob(
        True,
        doc="Whether the smoke gate runs. Off, the gate reports that it is disabled and runs no check, and merge and ci behave as they did before the gate existed.",
    )
    budget_s: int = knob(
        60,
        doc="Seconds the whole smoke run may take. A check that is still running at the deadline is stopped and recorded `unavailable` (never passed), and the checks after it are not started.",
        check=int_at_least(1),
    )
    on_unavailable: str = knob(
        "unavailable",
        doc="What the gate does when a check cannot run (ruff or bandit missing, a command that did not start, the budget spent). 'unavailable' (default, D-merge-smoke-gate-accepted-2026-11-11): that check is recorded unavailable, never passed, and the other checks still run; the gate does not refuse. 'refuse': an unavailable check refuses like a failed one. A check that ran and failed refuses in both modes.",
        choices=("unavailable", "refuse"),
        strictest=("refuse", "a check that could not run refuses the merge"),
    )
    probe: bool = knob(
        True,
        doc="Run the import probe: every module that registers a command family, a config section or an event handler is imported in a fresh interpreter, and one that fails to import fails the gate naming the module. The module list is derived from the registries' own directories, never kept by hand.",
    )
    ruff_command: str = knob(
        "ruff",
        doc="The ruff executable. `<command> check` and `<command> format --check` run on the changed Python files. A command that is not found records that check unavailable.",
    )
    bandit_command: str = knob(
        "bandit -q -ll",
        doc="The bandit command line, run on the changed Python files outside the tests directories (the project's severity threshold is its `-ll`). A command that is not found, or that exits with an error rather than findings, records that check unavailable.",
    )
    test_command: str = knob(
        "python -m pytest -q -x",
        doc="The command run with the changed or new test files of the item appended. No such file: the check is skipped, not passed.",
    )
