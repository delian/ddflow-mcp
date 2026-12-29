"""What the whole-tree checks say of a change: which failures are its own (moved here from the
merge's guard, api/lifecycle/merge_tree_guards.py, so that ci's first checks ask the same rule).

A failure the base shows too, with the same text, is named and does not count. One that the base
passes, or fails in another way, is the change's own. One that could not be compared proves
nothing, and is no pass: ``unavailable``.

Ports and adapters: a service, with no port of its own. The checks run through `runner_stages` (the
command runner port), the base's trees come from `scratch.merge_tree` (git, through its adapter),
and the base's answers from `gates.baseline_red` with its store of recorded ones."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from .. import baseline_store as BS
from .. import ci_scope as CS
from .. import gates as G
from ..flakes import failure_evidence
from ..gates import baseline_red as BR
from ..gates.runner import run_command_gate
from ..testrunner.counts import counts_of
from ..testrunner.shell import single_invocation
from ..testselect import fail_fast, run_command
from . import runner_stages as RS
from . import tree_guards as TG
from .scratch import merge_tree

PASSED, FAILED, UNAVAILABLE = "passed", "failed", "unavailable"
#: Failing ids a message names before "...".
SHOWN = 5


@dataclass
class Found:
    """What the checks said of one landing."""

    outcome: str = PASSED
    why: str = ""
    #: failures the base shows too
    already: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    #: with `Run.prove`: the failing tests the base is shown to pass, or to fail with another text
    new: list[str] = field(default_factory=list)
    output: str = ""  #: what the checks printed on the changed tree

    def note(self, outcome: str, why: str) -> None:
        """Add one check's answer: a failure outranks no answer, which outranks a pass."""
        rank = (PASSED, UNAVAILABLE, FAILED)
        if rank.index(outcome) > rank.index(self.outcome):
            self.outcome = outcome
        self.why = "; ".join(filter(None, [self.why, why]))


@dataclass(frozen=True)
class Run:
    """What every step of one judgement needs."""

    repo: Path
    cfg: Any
    target: str  #: the base commit the branch is judged against
    tick: Any  #: ``(renew the lease, every seconds)`` or None
    #: when all of it must be over, on the monotonic clock; 0: `[ci].timeout_s` for each check
    ends: float = 0.0
    suite: Any = None  #: the plan of the scopes that contain the checks; None: the watcher
    prove: bool = False  #: fill `Found.new`, which may take one more run of the base

    def left(self) -> int:
        """The seconds the next command may take, one at least; ask `over` before it starts."""
        if not self.ends:
            return int(self.cfg.ci.timeout_s)
        return max(1, round(self.ends - CLOCK.monotonic()))

    def over(self) -> bool:
        return bool(self.ends) and CLOCK.monotonic() >= self.ends


def some(names: list[str]) -> str:
    return ", ".join(names[:SHOWN]) + (" ..." if len(names) > SHOWN else "")


def suite_command(repo: Path, cfg, tree: Path) -> str:
    """The project's test command the guard files are narrowed from: the one ci narrows from (the
    pre-commit `tests` hook, else `[ci].command`), so both build the same checks; the unit_tests
    gate's command only where neither exists."""
    unit = G.load_gates(repo, cfg).get("unit_tests")
    found = CS.tests_entry(tree) or cfg.ci.command.strip()
    return found or (unit.command if unit is not None else "")


def _tests_failed(run: Run, check: TG.Check, tree: Path, suite: str, output: str, found: Found):
    """Settle a failed guard-test stage: each failing id is run on the base, and one that passes
    there or fails differently is the landing's own."""
    ev = failure_evidence(output, run.cfg)
    ids = list(ev.get("failed_tests") or [])
    # the guards ran with the suite's fail-fast lifted, and the base is asked the same way
    suite, why = TG.every_test(run.cfg, suite, tree)
    if why or fail_fast(check.command, cfg=run.cfg, root=tree):
        found.note(
            FAILED,
            f"{check.id}: {some(ids)}; {why or 'the guards stopped at their first failure'}, so what else fails is unknown",
        )
        return
    if not ids or ev.get("failed_tests_more"):
        found.note(FAILED, f"{check.id} failed and not every failing test could be named")
        return
    gdef = G.load_gates(run.repo, run.cfg).get("unit_tests")
    if gdef is None:
        found.note(FAILED, f"{check.id}: {some(ids)} (no unit_tests gate to run the base with)")
        return
    tick, every = run.tick or (None, 0)

    def ask(gate, cwd):
        if run.over():
            return UNAVAILABLE, {"reason": "the time of the run is over"}
        if run.ends:
            gate = replace(gate, timeout_s=min(int(gate.timeout_s) or run.left(), run.left()))
        return run_command_gate(gate, cwd, cfg=run.cfg, on_tick=tick, tick_s=every)

    on_base = BR.on_base(
        run.repo,
        run.target,
        replace(gdef, command=suite),
        ids,
        ask,
        int(run.cfg.gates.baseline_cache_ttl_s),
        tree,
        BR._failure_sigs(ev),
    )
    rest = _weigh(check, ids, on_base, found)
    if run.prove and (on_base.get("different") or not run.over()):
        found.new += on_base.get("different") or (
            rest if rest and _passes_on_base(run, replace(gdef, command=suite), rest, ask) else []
        )


def _passes_on_base(run: Run, gdef, ids: list[str], ask) -> bool:
    """Whether every one of ``ids`` runs on the base and passes there. `baseline_red.on_base` does
    not say it: a test the base lacks is for it one that does not fail there."""
    with merge_tree(run.repo, run.target, "") as (tree, _why):
        command = run_command(gdef.command, ids, tree) if tree is not None else ""
        if not command:
            return False
        outcome, ev = ask(replace(gdef, command=command), tree)
    passed = counts_of(" ".join(ev.get("summary") or ())).get(PASSED, 0)
    return outcome == PASSED and passed >= len(ids)


def _weigh(check: TG.Check, ids: list[str], on_base: dict, found: Found) -> list[str]:
    """Sort the failing ``ids`` by what the base said: the same failure text on both sides is
    main's; a failure the base fails too with a text missing on either side proves nothing; one the
    base could not run is unknown; any other is the landing's own. Returns those the base did not fail."""
    failing = set(on_base.get("still_failing") or ())
    unproven = set(on_base.get("uncompared") or ()) & failing
    still = failing - unproven
    blind = [i for i in on_base.get("unmeasured") or () if i not in failing]
    new = [i for i in ids if i not in failing and i not in blind]
    found.already += [i for i in ids if i in still]
    if new:
        found.note(FAILED, f"{check.id}: {some(new)}")
    if blind:
        found.note(UNAVAILABLE, f"{check.id}: {some(blind)} could not be run on the base")
    if seen := [i for i in ids if i in unproven]:
        why = "fail on the base too, but their failure texts could not be compared"
        found.note(UNAVAILABLE, f"{check.id}: {some(seen)} {why}")
    return new


def _command_failed(run: Run, check: TG.Check, output: str, found: Found) -> None:
    """Settle a failed command: the same output on the base alone is the base's own failure. Only
    for one invocation: in `a && b` a failing `a` leaves `b` unrun on both sides, so the same output
    says nothing of what `b` would have found."""
    if single_invocation(check.command.removeprefix("SKIP= ")) is None:
        tail = [ln.strip() for ln in output.splitlines() if ln.strip()][-SHOWN:]
        found.note(
            FAILED, f"{check.id} failed (a compound command: main is not asked): {' | '.join(tail)}"
        )
        return
    with merge_tree(run.repo, run.target, "") as (base_tree, why):
        if base_tree is None:
            found.note(FAILED, f"{check.id} failed (the base could not be checked: {why})")
            return
        scope, _last, said = RS.run_tree_checks(
            run.cfg, base_tree, [check], run.left(), run.tick, run.suite
        )
    same = scope.ok.get(check.id) is False and BS.digest_of(said) == BS.digest_of(output)
    if same and check.id not in scope.unran:
        found.already.append(check.id)
        return
    tail = [ln.strip() for ln in output.splitlines() if ln.strip()][-SHOWN:]
    found.note(FAILED, f"{check.id} failed: {' | '.join(tail)}")


def run_checks(run: Run, checks, tree: Path, suite: str, landing: str, source: str) -> Found:
    found, states, tests = Found(), {}, None
    for check in checks:
        if run.over():
            states[check.id] = UNAVAILABLE
            found.note(UNAVAILABLE, f"{check.id} was not run: the time of the run is over")
            continue
        scope, last, output = RS.run_tree_checks(
            run.cfg, tree, [check], run.left(), run.tick, run.suite
        )
        found.output += output
        if scope.tree_tests is not None:
            tests = (tests or 0) + scope.tree_tests
        if check.id in scope.unran:
            states[check.id] = UNAVAILABLE
            found.note(UNAVAILABLE, f"{check.id} gave no answer: {last.reason or last.code}")
        elif scope.ok.get(check.id):
            states[check.id] = PASSED
        else:
            states[check.id] = FAILED
            if check.tests:
                _tests_failed(run, check, tree, suite, output, found)
            else:
                _command_failed(run, check, output, found)
    found.evidence = {
        "sha": source,
        "base_sha": run.target,
        "tree": landing,
        "checks": states,
        "files": sum(len(c.files) for c in checks),
        "tests": tests,
        "digest": TG.digest(checks),
        "already_failing": found.already,
    }
    return found
