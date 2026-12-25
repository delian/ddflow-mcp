"""Run named tests by themselves in one tree and say which failed (B29e239b4b5).

The scheduled whole-suite run asks this twice: are its failing tests flaky (`flaky_rerun`), and at
which commit did they start to fail (`history_walk`). One run answers for every named test at once.

Ports: the `[test_runner]` adapter narrows the project's command and reads its output; the command
gate runner executes it. Nothing here knows a language.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import testrunner as TRN
from ..gates import runner as G
from ..gates.defs import GateDef

#: The id these runs go by: not `unit_tests`, whose results are cached by content.
GATE_ID = "member_probe"


class Spent(Exception):
    """The runs one search may spend are used up."""


class Runs:
    """How many test runs one search may still make."""

    def __init__(self, cap: int) -> None:
        self.cap, self.spent = cap, 0

    def take(self) -> None:
        if self.spent >= self.cap:
            raise Spent(f"its {self.cap} test runs are spent")
        self.spent += 1


@dataclass(frozen=True)
class Seen:
    """What one run said of the named tests. ``why`` is set when it could not tell: then the other
    fields say nothing."""

    failed: frozenset[str] = frozenset()
    passed: frozenset[str] = frozenset()
    absent: frozenset[str] = frozenset()
    why: str = ""


#: ``look(tree, ids)``: one run of ``ids`` in ``tree``.
Look = Callable[[Path, Sequence[str]], Seen]


def looker(command: str, env: Mapping[str, str], cfg: Any, runs: Runs) -> Look:
    """A `Look` over the project's test ``command`` and its gate's ``env``; each run is taken from
    ``runs``."""

    def execute(
        runner: Any, tree: Path, asked: Sequence[str]
    ) -> tuple[str, Mapping[str, Any], str]:
        # one failure must not keep the other named tests from running
        lifted = runner.lift_fail_fast(command, env)
        whole, own = lifted if lifted is not None else (command, env)
        probe = runner.probe_command(whole, list(asked), tree)
        if not probe:
            return "unavailable", {"reason": "the command cannot be narrowed to these tests"}, ""
        runs.take()
        said: list[str] = []
        outcome, ev = G.run_command_gate(
            GateDef(id=GATE_ID, command=probe, env=dict(own)),
            tree,
            cfg=cfg,
            keep_output=lambda out: said.append(out) or "",
        )
        return outcome, ev, "".join(said)

    def look(tree: Path, ids: Sequence[str]) -> Seen:
        runner = TRN.resolve(command, cfg, tree)
        if runner is None:
            return Seen(why="no test runner reads the test command")
        here = [i for i in ids if runner.locate(tree, i) == i]
        absent = frozenset(ids) - set(here)
        if not here:
            return Seen(absent=absent)
        outcome, ev, out = execute(runner, tree, here)
        loose = runner.loosen(here)
        # a parametrised case this tree does not have yet: ask for its test, and match the case
        loosened = outcome == "failed" and runner.not_found(ev) and loose != here
        if loosened:
            outcome, ev, out = execute(runner, tree, loose)
        rows = [str(r["id"]) for r in runner.failures(out)] if outcome == "failed" else []
        failed = frozenset(i for i in here if any(runner.names(r, i) for r in rows))
        if outcome == "passed" and runner.ran_nothing(out):
            return Seen(why="the run passed without running a test")
        if outcome not in ("passed", "failed"):
            return Seen(why=str(ev.get("reason") or "").strip()[:200] or f"the run was {outcome}")
        if outcome == "failed" and (not rows or (not failed and not loosened)):
            return Seen(why="the run failed without naming one of these tests")
        rest = frozenset(here) - failed
        cut = runner.lift_fail_fast(command, env) is None and runner.stops_early(command)
        if failed and rest and cut:  # the rest may never have run
            return Seen(why="the test command stops at its first failure")
        if not loosened:
            return Seen(failed=failed, passed=rest, absent=absent)
        if rest and any(r in loose for r in rows):
            return Seen(why="the run failed a test without saying which of its cases")
        # the looser run does not say whether a case that did not fail is there at all
        return Seen(failed=failed, absent=absent | rest)

    return look
