"""Can the scheduled whole-suite run ever judge an item's suite? (B3467436066)

A gate leaves its suite to that run (`testscope`) only when the run can settle it. It cannot when no
`[test_runner]` adapter reads the command (`make check`, `npm test`), when the command or the test
config leaves tests out of the run (`cirun.deferred` refuses such a suite), or when the item lands by
no `ddflow merge`, which is what requests the run. Then the gate runs the project's command itself:
a suite left to a run that never judges it is a suite nobody runs.

Ports and adapters: this service composes the `[test_runner]` port (`testrunner.resolve`,
`hides_paths`) with the gate definitions (`gates.defs`); it starts nothing and adds no port.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import testrunner as TRN
from .gates.defs import load_gates


def cannot_judge(cfg: Any, it: Any, command: str, tree: Path) -> str:
    """Why the scheduled run cannot judge ``command``'s suite for ``it``, "" when it can."""
    if not (getattr(it, "branch", "") or getattr(it, "merged_sha", "")):
        return "the item has no branch whose merge would request the scheduled run"
    runner = TRN.resolve(command, cfg, tree)
    if runner is None:
        return "no [test_runner] adapter reads the command, so the scheduled run cannot judge it"
    gate = load_gates(tree, cfg).get("unit_tests")
    if runner.hides_paths(command, dict(gate.env) if gate is not None else {}, tree):
        return "the command or the test config leaves tests out, which the scheduled run refuses"
    return ""
