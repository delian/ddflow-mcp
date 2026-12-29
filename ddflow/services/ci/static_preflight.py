"""The cheap static checks a ci run begins with (CI-static-preflight).

A run that is going to fail on a static rule (a file one line too long, an unlisted constant) said
so only after its selected tests, 10 to 20 minutes later. `[ci].preflight` names the test files of
such rules; `check` runs them on the merged tree before any stage, and the run stops when one fails
newly. What is new is decided by the rule of the merge's whole-tree checks (`tree_judge`): the
base's own failures, with the same text, stop nothing, and neither does a check without an answer.

`spare` then takes the files that passed out of the later stages of a selected run; a stage that
held no other counts as passed. Files that failed stay in: the run records them as it always has. A
whole-suite run is one command, which runs them again with all the rest. What the first checks cost
comes off the run's own time.

Ports and adapters: no new port. The files are found and the command is made by `tree_guards`, the
stage runs through `runner_stages`, and the base is asked through `gates.baseline_red`."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...config import Config
from ...infra import worktree as W
from .. import ci_scope as CS
from ..testselect import run_command
from . import tree_guards as TG
from . import tree_judge as TJ
from .types import Result

#: The stage id, in the evidence and in what a failure names.
STAGE = "preflight"


@dataclass(frozen=True)
class Said:
    """What the first checks said of a tree."""

    stop: str = ""  #: why the run ends here, "" to go on
    lines: tuple[str, ...] = ()  #: what is to be said although the run goes on
    done: frozenset[str] = frozenset()  #: the files that passed: no later stage runs them
    evidence: dict[str, Any] = field(default_factory=dict)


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
    stage = TG.tests_check(
        cfg, tree, suite, globs, stage=STAGE, label="first checks", setting="[ci].preflight"
    )
    if stage is None:
        return Said(
            lines=(f"first checks: no test file matches [ci].preflight ({TJ.some(globs)})",)
        )
    found = TJ.run_checks(TJ.Run(repo, cfg, base, tick, budget), [stage], tree, suite, "", sha)
    lines = []
    if found.already:
        lines.append(f"first checks: already failing on the base: {TJ.some(found.already)}")
    if found.outcome == TJ.UNAVAILABLE:
        lines.append(f"first checks: no verdict, so they stop nothing: {found.why}")
    clean = found.outcome == TJ.PASSED and not found.already
    evidence = {
        "outcome": found.outcome,
        "files": len(stage.files),
        "tests": found.evidence.get("tests"),
        "already_failing": found.already,
    }
    return Said(
        stop=_stopped(found.why, stage) if found.outcome == TJ.FAILED else "",
        lines=tuple(lines),
        done=frozenset(stage.files) if clean else frozenset(),
        evidence=evidence,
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
    budget: int,
) -> Result | None:
    """The first checks as a step of `runner.run`: the run ended by one that fails newly; else None,
    with what they said added to ``scope``'s why (the line the gate records), what they took of
    ``budget`` noted on it, and the files that passed taken out of its stages."""
    began = CLOCK.monotonic()
    said = check(repo, cfg, tree, sha=sha, base=W.rev(repo, base) or base, tick=tick, budget=budget)
    if said.stop:
        ended = {"scope": STAGE, "why": said.stop, "sha": sha, STAGE: said.evidence}
        return Result(
            "failed", command=cmd, sha=sha, merged_with=base, reason=said.stop, scope=ended
        )
    if scope is not None and cfg.ci.preflight:
        scope.first_s = CLOCK.monotonic() - began
        scope.why += "".join(f"; {line}" for line in said.lines)
        spare(cfg, tree, scope, CS.tests_entry(tree) or cfg.ci.command, said.done)
    return None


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
