"""The cheap static checks a ci run begins with (CI-static-preflight).

A run that is going to fail on a static rule (a file one line too long, an unlisted constant) said
so only after its selected tests, 10 to 20 minutes later. `[ci].preflight` names the test files of
such rules; `check` runs them on the merged tree before any stage, and the run stops when one fails
newly: when the base is shown to pass that test, or to fail it with another text (`tree_judge`, which
holds the merge's rule too). Everything else goes on: the base's own failures, a check without an
answer, a test the base lacks, a base that could not be asked.

`spare` then takes the files that passed out of the later stages of a selected run; a stage that
held no other counts as passed. Files that failed stay in: the run records them as it always has. A
whole-suite run is one command, which runs them again with all the rest. What the first checks cost
comes off the run's own time.

Ports and adapters: no new port. The files are found and the command is made by `tree_guards`, the
stage runs through `runner_stages`, and the base is asked through `gates.baseline_red`."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...config import Config
from ...infra import worktree as W
from .. import ci_scope as CS
from ..flakes import failure_evidence
from ..testselect import run_command
from . import runner_stages as RS
from . import suite_scope as SUITE_SCOPE
from . import tree_guards as TG
from . import tree_judge as TJ
from .types import Result

#: The stage id, in the evidence and in what a failure names.
STAGE = "preflight"


#: The least any later stage is given, as `runner_stages` has it.
FLOOR_S = 60


@dataclass
class Left:
    """The seconds a run has left."""

    seconds: int
    taken: float = 0.0  #: by the first checks

    def take(self, spent: float) -> None:
        self.taken += spent
        self.seconds = max(min(self.seconds, FLOOR_S), self.seconds - int(spent))


@dataclass(frozen=True)
class Said:
    """What the first checks said of a tree."""

    stop: str = ""  #: why the run ends here, "" to go on
    lines: tuple[str, ...] = ()  #: what is to be said although the run goes on
    done: frozenset[str] = frozenset()  #: the files that passed: no later stage runs them
    evidence: dict[str, Any] = field(default_factory=dict)
    output: str = ""  #: what they printed
    again: TG.Check | None = None  #: the stage, when the run goes on although it did not pass


def check(
    repo: Path,
    cfg: Config,
    tree: Path,
    *,
    sha: str,
    base: str,
    tick: Any = None,
    budget: int = 0,
) -> Said:
    """The first checks on ``tree``, which is ``sha`` merged with the commit ``base``. ``tick`` is
    ``(called while they run, every seconds)``; ``budget`` the seconds they may take (default:
    `[ci].timeout_s`)."""
    globs = list(cfg.ci.preflight)
    if not globs:
        return Said()
    suite = TJ.suite_command(repo, cfg, tree)
    stage = _check_of(cfg, tree, suite, globs)
    if stage is None:
        return Said(
            lines=(f"first checks: no test file matches [ci].preflight ({TJ.some(globs)})",)
        )
    scopes = SUITE_SCOPE.plan(cfg, owner=RS._holder(tree, "HEAD"))
    if scopes.refusal:  # the run is refused for it where its stages start, and nothing runs here
        return Said()
    found = TJ.run_checks(
        TJ.Run(repo, cfg, base, tick, CLOCK.monotonic() + budget if budget else 0.0, scopes, True),
        [stage],
        tree,
        suite,
        "",
        sha,
    )
    lines = []
    if found.already:
        lines.append(f"first checks: already failing on the base: {TJ.some(found.already)}")
    if found.outcome == TJ.UNAVAILABLE:
        named = TJ.some(list(stage.files))
        lines.append(f"first checks: no verdict of {named}, so they stop nothing: {found.why}")
    elif found.outcome == TJ.FAILED and not found.new:
        lines.append(f"first checks: not shown to be new, so they stop nothing: {found.why}")
    clean = found.outcome == TJ.PASSED and not found.already
    evidence = {
        "outcome": found.outcome,
        "files": len(stage.files),
        "tests": found.evidence.get("tests"),
        "already_failing": found.already,
        "suite_scope": scopes.evidence(),
    }
    return Said(
        stop=_stopped(f"{stage.id}: {TJ.some(found.new)}", stage) if found.new else "",
        lines=tuple(lines),
        done=frozenset(stage.files) if clean else frozenset(),
        evidence=evidence,
        output=found.output,
        again=None if found.new or clean else stage,
    )


def settle(
    repo: Path,
    cfg: Config,
    tree: Path,
    sha: str,
    base: str,
    cmd: str,
    scope: Any,
    tick: Any,
    left: Left,
) -> tuple[Result | None, Any]:
    """The first checks as a step of `runner.run`: ``(the run ended by one that fails newly, else
    None; the scope the run goes on with)``. They run within ``left`` and it pays for them. The scope
    says what they said; what passed is out of its stages, and what did not is in one."""
    if not cfg.ci.preflight:
        return None, scope
    began = CLOCK.monotonic()
    said = check(
        repo, cfg, tree, sha=sha, base=W.rev(repo, base) or base, tick=tick, budget=left.seconds
    )
    spent = CLOCK.monotonic() - began
    left.take(spent)
    if said.stop:
        return _ended(cfg, said, sha, base, cmd, spent), scope
    if scope is None and said.again:  # the suite's command alone cannot show that it ran them
        scope = CS.Plan("full", "the whole suite")
    if scope is None:  # nothing is planned, so no record's why can carry it
        sys.stderr.writelines(f"ci: {line}\n" for line in said.lines)
        return None, None
    scope.first_s = spent
    scope.why += "".join(f"; {line}" for line in said.lines)
    entry = CS.tests_entry(tree) or cfg.ci.command
    spare(cfg, tree, scope, entry, said.done)
    if said.again:
        _again(cfg, tree, scope, said.again, TJ.suite_command(repo, cfg, tree))
    return None, scope


def _ended(cfg: Config, said: Said, sha: str, base: str, cmd: str, spent: float) -> Result:
    """The failed run: with what the checks printed, as a failed stage leaves it in the record."""
    return Result(
        "failed",
        command=cmd,
        sha=sha,
        merged_with=base,
        reason=said.stop,
        output=said.output,
        failures=failure_evidence(said.output, cfg),
        elapsed_s=spent,
        scope={"scope": STAGE, "why": said.stop, "sha": sha, STAGE: said.evidence},
    )


def _again(cfg: Config, tree: Path, scope: Any, stage: TG.Check, suite: str) -> None:
    """Plan the first checks once more as the last stage, for the files no other stage holds: the
    run records and weighs a check that did not pass as it does any other."""
    held = {*scope.tests, *scope.always, *(f for c in scope.tree_checks for f in c.files)}
    files = [f for f in stage.files if f not in held]
    if stage.problem or len(files) == len(stage.files):
        scope.tree_checks = [*scope.tree_checks, stage]
    elif files:
        rest = _check_of(cfg, tree, suite, files)
        scope.tree_checks = [*scope.tree_checks, rest or stage]


def _check_of(cfg: Config, tree: Path, suite: str, globs: list[str]) -> TG.Check | None:
    """The stage of the first checks for the files ``globs`` name."""
    return TG.tests_check(
        cfg, tree, suite, globs, stage=STAGE, label="first checks", setting="[ci].preflight"
    )


def _stopped(why: str, stage: TG.Check) -> str:
    return (
        f"the first checks failed, so no other test ran: {why}. The base does not fail this way. "
        f"Fix it and run ci again; they alone: `{stage.command}`"
    )


def spare(cfg: Config, tree: Path, scope: Any, entry: str, done: frozenset[str]) -> None:
    """Take the files of ``done`` out of the stages ``scope`` plans. ``entry`` is the test command
    its stages are narrowed from. A stage of which nothing is left does not run and has passed; its
    files stay in the record, with the digest taken when it was planned: they did pass in this run."""
    if scope is None or not done or not entry:
        return
    for stage, command in (("selected", "command"), ("always", "always_command")):
        files = scope.tests if stage == "selected" else scope.always
        said = _without(cfg, tree, files, getattr(scope, command), entry, done)
        setattr(scope, command, said)
        if files and not said:
            scope.ok[stage] = True
    kept = []
    for c in scope.tree_checks:
        said = _without(cfg, tree, c.files, c.command, entry, done, guards=True)
        if c.tests and c.files and c.command and not said:
            scope.ok[c.id] = True
        kept.append(replace(c, command=said))
    scope.tree_checks = kept


def _without(
    cfg: Config, tree: Path, files, command: str, entry: str, done: frozenset[str], *, guards=False
) -> str:
    """``command``, which runs ``files``, without those of ``done``; "" when none is left. As it is
    when it holds none of them or cannot be narrowed."""
    left = [f for f in files if f not in done]
    if not command or len(left) == len(files):
        return command
    if not left:
        return ""
    if not guards:
        return run_command(entry, left, tree, cfg) or command
    rest = TG.tests_check(cfg, tree, entry, left)
    return rest.command if rest and rest.command else command
