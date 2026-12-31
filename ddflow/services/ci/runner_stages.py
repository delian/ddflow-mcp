"""The stage execution of a ci run (split out of `runner.py`, r-small-files)."""

from __future__ import annotations

import shlex
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path

from ...adapters.env import DEFAULT as ENV
from ...adapters.proc import current_pid
from ...adapters.scopecontrol import ScopeControl
from ...config import Config
from ...infra import fsio
from .. import ci_scope as CS
from .. import durations as DU
from .. import suitelock as SL
from .. import testrunner as TRN
from .. import workers as WK
from ..cmdrunner import CommandRun, CommandRunner, Declared
from ..flakes import failed_tests
from ..gateenv import child_env, own_setting_names
from ..gates.baseline import test_check
from ..gates.pycache_warm import _ci_cache_held, _filled_by_the_tests
from . import conditions as CD
from . import precommit as PC
from . import suite_scope as SUITE_SCOPE
from . import tree_guards as TG
from .owner_watchdog import watch_env
from .precommit import PRE_COMMIT_CONFIG
from .types import Check, Result


@contextmanager
def contained(suite, control: ScopeControl | None = None) -> Iterator[str]:
    """The unit name for ONE stage ("" = the watcher), and its scope stopped when the stage ends,
    by any path (PC-scope-teardown): a child that left the process group (`setsid`) would
    otherwise live to the wall-clock cap. Only the unit this plan handed out is stopped."""
    plan = suite or SUITE_SCOPE.ScopePlan("off")
    name = plan.next_unit()
    try:
        yield name
    finally:
        plan.release(name, control)


TESTS_FAILED = 1  #: pytest's exit when its tests ran to the end and some failed


def stage_env(cfg: Config) -> dict[str, str]:
    """The environment of a ci stage (the hooks, the selected and the always tests): the gate's
    child environment without the variables a declared knob reads (`DDFLOW_<SECTION>_<KNOB>`).

    Such a variable is a setting of THIS run -- `DDFLOW_CI_TESTS_SCOPE=full` is the only way to
    a whole-suite ci gate -- and the run has consumed it. Handed on, it changed the project's
    own tests that assert the defaults (41 spurious failures, Bdee1274a70). `[ci].keep_env`
    keeps the ones a project's tests want to see; a name no knob reads is the project's own."""
    keep = set(getattr(cfg.ci, "keep_env", ()))  # a bare test double has no such field
    own = own_setting_names()
    env = {k: v for k, v in child_env(cfg, ci=True).items() if k in keep or k not in own}
    return _filled_by_the_tests(env)


def _killed(p) -> bool:
    """Whether ``p`` ran and was killed by a signal: the OS reports a negative return code
    (e.g. -15 for SIGTERM), which is no verdict (B512a5d7f35)."""
    return p.code is not None and p.code < 0


def _worker_log(scope) -> dict[str, dict]:
    """The scope's record of the worker counts used, stage -> the count and its inputs."""
    used: dict[str, dict] = {}
    if scope is not None:
        scope.workers = used
    return used


def _with_workers(
    cmd: str, cfg: Config, used: dict[str, dict], stage: str, holding_suite: bool = False
) -> str:
    """``cmd`` with ``{workers}`` replaced, the count and its inputs noted under ``stage``."""
    # the hook entry a selection is cut from says `-n auto`, with or without a `{workers}` beside it
    cmd, auto = WK.settle(cmd, cfg, holding_suite=holding_suite)
    if auto:
        used[stage] = {"n": auto.n, **auto.inputs}
    return cmd


def _holder(repo: Path, ref: str) -> str:
    return ENV.get("DDFLOW_AGENT") or f"{ref} of {repo} (pid {current_pid()})"


@contextmanager
def localize_hooks(
    tree: Path,
    cfg: Config,
    cmd: str,
    used: dict[str, dict],
    *,
    source=None,
    cores=None,
    holding_suite: bool = False,
) -> Iterator[str]:
    """``cmd``, or -- when the pre-commit config of ``tree`` says ``-n auto`` (one pytest worker
    per core) -- ``cmd`` reading a temporary copy that says the count this host can afford now
    (`workers.compute`; its inputs go to ``used``). The committed file is untouched: GitHub CI
    keeps ``auto``."""
    config = tree / PRE_COMMIT_CONFIG
    w = None
    if "pre-commit run" in cmd and config.is_file():
        text, w = WK.localize_auto(
            config.read_text(encoding="utf-8"),
            cfg,
            source=source,
            cores=cores,
            holding_suite=holding_suite,
        )
    if w is None:
        yield cmd
        return
    used["hooks"] = {"n": w.n, "replaces": "-n auto", **w.inputs}
    with fsio.temp_text(text, ".yaml") as name:
        yield cmd.replace("pre-commit run", f"pre-commit run -c {shlex.quote(str(name))}")


def _execute(
    cfg: Config,
    tree: Path,
    cmd: str,
    scope,
    budget: int,
    tick=None,
    holding_suite=False,
    used=None,
    env_extra=None,
):
    """(the run that decided the verdict, the output of the run before it, and the run's own
    elapsed seconds summed across its stages): the command as written, or -- for a selected
    scope -- the hooks without the suite, then the selected tests on the same tree."""
    selected = scope is not None and scope.scope == "selected"
    used = _worker_log(scope) if scope is not None else (used if used is not None else {})
    cmd = _with_workers(cmd, cfg, used, "command", holding_suite=holding_suite)
    suite = SUITE_SCOPE.plan(cfg, owner=_holder(tree, "HEAD"))
    if suite.refusal:  # suite_scope=required with no systemd: refuse, never run uncontained
        return (
            Result(
                "unavailable",
                command=cmd,
                reason=suite.refusal,
                scope={"suite_scope": suite.evidence()},
            ),
            "",
            0.0,
        )
    CD.note(scope, tree)  # the load before anything runs, the warm-up included
    with (
        localize_hooks(tree, cfg, cmd, used, holding_suite=True)
        if holding_suite
        else nullcontext(cmd) as cmd
    ):
        p, before, spent = _run_stages(
            cfg,
            tree,
            cmd,
            scope,
            budget,
            tick,
            used,
            selected,
            holding_suite,
            env_extra,
            suite,
        )
    CD.note_cache(scope, _ci_cache_held(stage_env(cfg)))
    return p, before, spent


def _run_stages(  # noqa: PLR0913, PLR0917 -- one keyword per stage facet; suite is the scope decision
    cfg: Config,
    tree: Path,
    cmd: str,
    scope,
    budget: int,
    tick,
    used,
    selected,
    holding_suite=False,
    env_extra=None,
    suite=None,
):
    """Returns ``(run, prefix, elapsed)`` on BOTH paths: the run that decided the verdict, the
    output emitted before it, and the run's own elapsed seconds summed across its stages
    (``spent`` is initialized from the first stage's ``elapsed_s`` and accumulated per later
    one, so the selected+always stages are included -- B28537b615d)."""
    on_tick, tick_s = tick or (None, 0)

    own = bool(PC._steps(cmd))  # else run without `--verbose`

    # The operator's own [ci].command, run as they wrote it; on timeout its whole
    # process group dies, not just the shell (Bed0f5b6d99).
    def one(step: PC._Step, left: int) -> CommandRun:
        with contained(suite) as unit:
            got = CommandRunner().run(
                Declared(step.command, "[ci].command"),
                cwd=tree,
                env={
                    **stage_env(cfg),
                    **(env_extra or {}),
                    **watch_env(left),
                    **({"SKIP": scope.skip} if selected else {}),
                    **DU.stage_env(tree),
                },
                timeout_s=left,
                check_installed=False,  # checked before the scratch worktree was made
                on_tick=on_tick,
                tick_s=tick_s,
                suite_scope=unit,
            )
        CD.note(scope, tree, step.name, got)
        return _judged(scope, step.name, got, _tests_of(step.command, got, cfg, tree, shown=own))

    p, check_seconds = PC._run_steps(cmd, budget, one, tree)
    spent = p.elapsed_s  # the run's own wall time, summed across its stages (B28537b615d)
    CD.note_checks(scope, check_seconds)
    unran: set[str] = set()  # stages whose process never started, or was killed: not a failure
    more = selected or bool(_tree_checks(scope))
    if more:
        scope.unran = unran
    if selected:
        scope.ok["hooks"] = p.ran and p.code == 0
        if not p.ran or _killed(p):  # killed by a signal: not a verdict (B512a5d7f35)
            unran.add("hooks")
    # after a whole suite that failed its own command still runs, so it has an answer too
    go_on = p.code == 0 if selected else not _killed(p)
    if not (more and p.ran and go_on):
        if selected:
            _say_what_ran(scope, unran)
        return p, "", spent
    return _run_test_stages(
        cfg,
        tree,
        scope,
        budget,
        used,
        tick,
        (p, spent),
        unran,
        holding_suite,
        env_extra,
        suite,
    )


def _run_test_stages(  # noqa: PLR0913, PLR0917
    cfg: Config,
    tree: Path,
    scope,
    budget: int,
    used,
    tick,
    hooks,
    unran: set[str],
    holding_suite,
    env_extra=None,
    suite=None,
):
    """`_run_in_turn`, on test workers drawn from the host's pool for all the stages together
    (`suitelock.test_workers`; a run that holds the suite slot has them). ``scope.queued_s`` is the
    wait, which is no part of the run's own seconds. With no workers no test ran: unavailable."""
    on_tick, tick_s = tick or (None, 0)
    todo = [stage for stage in _stages(scope) if not stage.problem]
    try:
        with SL.test_workers(
            cfg,
            [] if holding_suite else [s.command for s in todo],
            _holder(tree, "HEAD"),
            on_tick=on_tick,
            tick_s=tick_s,
        ) as waited:
            scope.queued_s = waited
            return _run_in_turn(
                cfg, tree, scope, budget, used, tick, hooks, unran, holding_suite, env_extra, suite
            )
    except SL.SuiteBusy as busy:
        scope.queued_s = busy.waited_s
        unran.update(stage.id for stage in todo)
        scope.ok[todo[0].id] = False  # the first that could not run; the others follow it
        _say_what_ran(scope, unran)
        return CommandRun("unavailable", reason=str(busy)), hooks[0].output, hooks[1]


def _run_in_turn(  # noqa: PLR0913, PLR0917
    cfg: Config,
    tree: Path,
    scope,
    budget: int,
    used,
    tick,
    hooks,
    unran: set[str],
    holding_suite,
    env_extra=None,
    suite=None,
):
    """Run the stages after the hooks passed, or after a whole suite whatever it said (the selected tests, the always-run guards, then the
    whole-tree checks) and fold the verdict into ``scope``. ``hooks`` is the hook stage's
    ``(run, elapsed seconds)``. A stage that ran and failed does not stop the next one; a stage
    whose process gave no answer (a timeout) does, and a check that could not be built
    (``problem``) is only itself unavailable."""
    p, spent = hooks
    before = p.output
    todo = _stages(scope)
    if not todo:  # the first checks left nothing to run: the hooks' output is told once
        p = replace(p, out="", err="")
    red = p if p.code else None  # the first stage that failed: a whole suite may have already
    dark = None  # the first that gave no answer
    red_id = "suite" if red is not None else ""  # which stage ``red`` is
    failed, mute = int(red is not None), []  # how many failed; those that did not say what
    for at, stage in enumerate(todo):
        if stage.problem:
            p = CommandRun("unavailable", reason=f"{stage.name}: {stage.problem}")
        else:
            cmd_ = _with_workers(stage.command, cfg, used, stage.id, holding_suite=holding_suite)
            before += f"\n$ {cmd_}\n"
            left = max(min(budget, 60), budget - int(spent))  # what is left, 60 s at least
            p = _run_stage(cfg, tree, stage, cmd_, left, tick, holding_suite, env_extra, suite)
            spent += p.elapsed_s
            CD.note(scope, tree, stage.id, p)
            p = _counted(
                stage,
                _judged(scope, stage.id, p, _tests_of(stage.command, p, cfg, tree)),
                scope,
                cfg,
                tree,
            )
        scope.ok[stage.id] = p.ran and p.code == 0
        if not p.ran or _killed(p):  # killed by a signal: not a verdict (B512a5d7f35)
            unran.add(stage.id)
        if stage.id != "selected":  # the guards' seconds, which say nothing of the selection
            scope.always_s += p.elapsed_s
        if not p.ran:
            dark = dark or p
        elif p.code != 0:
            failed += 1
            mute += [] if _finished(stage, p) else [stage.id]
            red_id = red_id if red is not None else stage.id
            red = red or p
        if at == len(todo) - 1 or (not p.ran and not stage.problem):
            break
        before += p.output
    return _settled(scope, unran, mute, failed, (red_id, red, dark), p), before, spent


def _settled(scope, unran: set[str], mute: list[str], failed: int, reds, last):
    """The deciding run once every stage ran. Alone, a crashed test stage fails the run by itself;
    beside named failures it would hide. A whole-tree check is no verdict even alone: the merge
    compares what it printed with the base, and every failure it printed may be the base's while
    the rest went unseen; when that one stage is the only failure, the run is unavailable."""
    red_id, red, dark = reds
    unran.update(m for m in mute if failed > 1 or m not in _STAGE_NAMES)
    _say_what_ran(scope, unran)
    if failed == 1 and red is not None and red_id in unran:
        red, dark = (
            None,
            dark or replace(red, status="unavailable", reason=_no_verdict(red_id, red)),
        )
    return _verdict(red, dark, last)


def _no_verdict(stage: str, p) -> str:
    return f"{stage} ended without a verdict (exit {p.code}): which guards would fail is unknown"


def _tests_of(command: str, p: CommandRun, cfg: Config, tree: Path, *, shown: bool = False) -> str:
    """What ran tests in a stage, for `tally.judge`: "pytest", "other" or "". pre-commit hides what
    a hook that passed printed, unless the output is ``shown`` (`PC._run_steps`: `--verbose`)."""
    if (runner := TRN.resolve(command, cfg, tree)) is not None:
        return "pytest" if runner is TRN.PYTEST else "other"
    checks = [ln for ln in p.output.splitlines() if PC._CHECK.match(ln)]
    ran = [ln.partition("...")[0] for ln in checks if not ln.rstrip().endswith("Skipped")]
    tests = [name for name in ran if test_check(Check(name, ok=True))]
    if not tests:
        return ""
    return "pytest" if shown and PC._runs_pytest(tree, tests) else "other"


def _judged(scope, stage: str, p: CommandRun, runner: str = "") -> CommandRun:
    """``p``, its test numbers noted beside the cost of its ``stage``; a clean exit of a run that
    lost tests is no verdict (B748641defa)."""
    from ..testrunner import tally as TL  # deferred: `gate status` starts without it

    tests, missing = TL.judge(p.output, runner)
    if not tests or not p.ran:
        return p
    if (stages := (getattr(scope, "conditions", None) or {}).get("stages", {})).get(stage):
        stages[stage]["tests"] = tests
    return (
        replace(p, status="unavailable", reason=f"{stage}: {missing}")
        if missing and not p.code
        else p
    )


def _run_stage(
    cfg: Config,
    tree: Path,
    stage: TG.Check,
    command: str,
    left: int,
    tick,
    holding_suite: bool,
    env_extra,
    suite,
) -> CommandRun:
    """One stage's process, at most ``left`` seconds."""
    on_tick, tick_s = tick or (None, 0)
    with (
        nullcontext() if holding_suite else SL.test_activity(),
        contained(suite) as unit,
    ):
        return CommandRunner().run(
            Declared(command, stage.source),
            cwd=tree,
            env={**stage_env(cfg), **(env_extra or {}), **watch_env(left), **DU.stage_env(tree)},
            timeout_s=left,
            check_installed=True,  # a missing runner is unavailable, not a failed test
            on_tick=on_tick,
            tick_s=tick_s,
            suite_scope=unit,
        )


def _tree_checks(scope) -> list[TG.Check]:
    """The whole-tree checks of ``scope`` ([] for a scope that plans none)."""
    return list(getattr(scope, "tree_checks", ()))


def _stages(scope) -> list[TG.Check]:
    """The stages of ``scope`` that have something to run, in order."""
    tests = (
        TG.Check("selected", _STAGE_NAMES["selected"], scope.command, tests=True),
        TG.Check("always", _STAGE_NAMES["always"], scope.always_command, tests=True),
    )
    return [s for s in (*tests, *_tree_checks(scope)) if s.command or s.problem]


def _counted(stage: TG.Check, p, scope, cfg: Config, tree: Path):
    """``p``, with the tests a tree guard stage ran noted on ``scope``; a clean exit over no test
    at all becomes unavailable."""
    if stage.id in _STAGE_NAMES or not p.ran:
        return p
    ran, nothing = TG.counted(stage, p.output, cfg, tree)
    if ran is not None:
        scope.tree_tests = (scope.tree_tests or 0) + ran
    return replace(p, status="unavailable", reason=nothing) if nothing and p.code == 0 else p


def _finished(stage: TG.Check, p) -> bool:
    """Whether a failed stage gave its whole answer. Tests did when the runner ended normally and
    lists them: a crash, a killed run or a collection error says nothing of the tests it never
    reached. `gate_baseline` reads a stage that ran red as one whose failures are among the failing
    ids, so a stage that lists none is marked as no verdict behind an earlier failure and cannot be
    accepted as baseline-red. A command that is no test run answers with its exit."""
    return not stage.tests or (p.code == TESTS_FAILED and bool(failed_tests(p.output)))


def _verdict(red, dark, last):
    """The run that decides: the first stage that failed, whatever the later ones did (their pass
    must not read as the run's), with the last stage's output, the part of the log not yet in the
    prefix; else the first that gave no answer, which is never a pass; else the last."""
    if red is None:
        return dark or last
    return red if red is last else replace(red, out=last.output or last.reason, err="")


def run_tree_checks(
    cfg: Config, tree: Path, checks: list[TG.Check], budget: int, tick=None, suite=None
):
    """``(scope, last run, output)`` of the whole-tree ``checks`` alone on ``tree``: the stages a selected ci
    runs, for a caller that has a tree and no selection. That caller is a merge, so these few files do
    not queue for test workers: a landing never waits for other agents' tests. ``scope.ok`` and ``scope.unran`` say how
    each ended. ``suite`` is the plan of the scopes that contain them (default: the watcher)."""
    scope = CS.Plan("tree", "the whole-tree checks", tree_checks=list(checks))
    scope.unran = set()
    start = (CommandRun("ran", code=0), 0.0)
    p, before, _spent = _run_in_turn(
        cfg, tree, scope, budget, _worker_log(scope), tick, start, scope.unran, False, suite=suite
    )
    return scope, p, before + p.output


_STAGE_NAMES = {
    "hooks": "the non-test hooks",
    "selected": "the selected tests",
    "always": "the always-run guards",
}


def _say_what_ran(scope, unran: set[str] = frozenset()) -> None:
    """Make the scope's ``why`` (the line the gate records) say what ran, not what was planned:
    a failed hook stage stops the test stages, failed guards end the run, and a selected scope
    that ran no test must not read as 'selected N files'. The stages after one that failed still
    run, so what they said is told beside it."""
    names = {**_STAGE_NAMES, **{c.id: f"the {c.name}" for c in _tree_checks(scope)}}
    first = ["hooks"] if getattr(scope, "scope", "selected") == "selected" else []
    asked = [*first, *(stage.id for stage in _stages(scope))]
    bad = next((st for st in asked if st in scope.ok and not scope.ok[st]), "")
    if not bad:
        return
    notrun = [names[st] for st in asked if st not in scope.ok]
    verb = "could not run" if bad in unran else "failed"
    scope.why += f"; {names[bad]} {verb}" + (
        f", so {' and '.join(notrun)} did not run" if notrun else ""
    )
    for later in asked[asked.index(bad) + 1 :]:
        if later in scope.ok:
            said = "passed" if scope.ok[later] else "failed"
            scope.why += f"; {names[later]} {'gave no verdict' if later in unran else said}"


def _stage_checks(scope) -> list[Check]:
    """One check per stage after the hooks that gave an answer: the selected tests, the always-run
    guards and each whole-tree check."""
    unran = getattr(scope, "unran", set())
    said = {k: ok for k, ok in scope.ok.items() if k not in unran}
    counts = {"selected": len(scope.tests), "always": len(scope.always)}
    tests = [Check(f"{k} tests ({n} files)", said[k]) for k, n in counts.items() if k in said]
    return tests + [Check(c.name, said[c.id]) for c in scope.tree_checks if c.id in said]
