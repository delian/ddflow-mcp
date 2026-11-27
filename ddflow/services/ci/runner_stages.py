"""The stage execution of a ci run (split out of `runner.py`, r-small-files)."""

from __future__ import annotations

import shlex
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path

from ...adapters.env import DEFAULT as ENV
from ...adapters.proc import current_pid
from ...config import Config
from ...infra import fsio
from .. import durations as DU
from .. import workers as WK
from ..cmdrunner import CommandRunner, Declared
from ..flakes import failed_tests
from ..gateenv import child_env, own_setting_names
from . import suite_scope as SUITE_SCOPE
from .owner_watchdog import clear_cut, was_cut
from .precommit import PRE_COMMIT_CONFIG
from .types import Result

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
    return {k: v for k, v in child_env(cfg, ci=True).items() if k in keep or k not in own}


#: ``CommandRun.kind`` of a stage that ran and was ended by the suite's owner watchdog at the run's
#: overall deadline: it gave no verdict (Bbf2de58397).
CUT = "deadline-cut"


def _mark_cut(p, env_extra):
    """``p``, marked `CUT` when it exited 1 -- the watchdog's own exit, which pre-commit passes on
    -- and its watchdog wrote the cut file its env names: the side channel, never the stage's
    output, which a test may fill with the same words. Another exit is the command's own."""
    if p.ran and p.code == 1 and was_cut(env_extra):
        return replace(p, kind=CUT)
    return p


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
    cmd, auto = WK.resolve(cmd, cfg, holding_suite=holding_suite)
    # the hook entry a selection is cut from says `-n auto` (one per core), with or without a
    # `{workers}` beside it
    cmd, more = WK.localize_auto(
        cmd, cfg, holding_suite=holding_suite, files=WK.count_test_files(cmd)
    )
    auto = more or auto  # what the command ends up with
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
    with (
        localize_hooks(tree, cfg, cmd, used, holding_suite=True)
        if holding_suite
        else nullcontext(cmd) as cmd
    ):
        return _run_stages(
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
    clear_cut(env_extra)
    # The operator's own [ci].command, run as they wrote it; on timeout its whole
    # process group dies, not just the shell (Bed0f5b6d99).
    p = CommandRunner().run(
        Declared(cmd, "[ci].command"),
        cwd=tree,
        env={
            **stage_env(cfg),
            **(env_extra or {}),
            **({"SKIP": scope.skip} if selected else {}),
            **DU.stage_env(),
        },
        timeout_s=budget,
        check_installed=False,  # checked before the scratch worktree was made
        on_tick=on_tick,
        tick_s=tick_s,
        suite_scope=(suite or SUITE_SCOPE.ScopePlan("off")).next_unit(),
    )
    p = _mark_cut(p, env_extra)
    spent = p.elapsed_s  # the run's own wall time, summed across its stages (B28537b615d)
    unran: set[str] = set()  # stages whose process never started, or was killed: not a failure
    if selected:
        scope.unran = unran
        scope.ok["hooks"] = p.ran and p.code == 0
        if not p.ran or _killed(p):  # killed by a signal: not a verdict (B512a5d7f35)
            unran.add("hooks")
    if not (selected and p.ran and p.code == 0):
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
    """Run the selected-then-always test stages after the hooks passed, and fold the verdict
    into ``scope``. Extracted from `_run_stages` so the stage fan-out stays under the
    complexity ratchet. ``hooks`` is the hook stage's ``(run, elapsed seconds)``."""
    p, spent = hooks
    on_tick, tick_s = tick or (None, 0)
    before = p.output
    stages = ((scope.command, "selected"), (scope.always_command, "always"))
    todo = [(c, label) for c, label in stages if c]
    red = None  # the selection, when it ran and failed: the guards still run after it
    for at, (raw, label) in enumerate(todo):
        cmd_ = _with_workers(raw, cfg, used, label, holding_suite=holding_suite)
        before += f"\n$ {cmd_}\n"
        clear_cut(env_extra)
        p = CommandRunner().run(
            Declared(cmd_, "the pre-commit `tests` hook"),
            cwd=tree,
            env={**stage_env(cfg), **(env_extra or {}), **DU.stage_env()},
            timeout_s=max(min(budget, 60), budget - int(spent)),  # what is left, 60 s at least
            check_installed=True,  # a missing runner is unavailable, not a failed test
            on_tick=on_tick,
            tick_s=tick_s,
            suite_scope=(suite or SUITE_SCOPE.ScopePlan("off")).next_unit(),
        )
        spent += p.elapsed_s
        scope.ok[label] = p.ran and p.code == 0
        # Killed by a signal (B512a5d7f35) or ended by the owner watchdog at the run's deadline
        # (Bbf2de58397): either way this stage gave no verdict.
        p = _mark_cut(p, env_extra)
        if not p.ran or _killed(p) or p.kind == CUT:
            unran.add(label)
        if label == "always":
            scope.always_s = p.elapsed_s
        if at == len(todo) - 1 or not p.ran:
            break
        red = None if scope.ok[label] else p
        before += p.output
    if red is not None:
        p = _selection_verdict(red, p, unran)
    _say_what_ran(scope, unran)
    return p, before, spent


def _selection_verdict(red, guards, unran: set[str]):
    """The run that decides a selection which failed before ``guards`` ran: the selection's own
    exit, whatever the guards did (their pass must not read as the run's), with their output, the
    part of the log not yet in the prefix.

    `_guards_unran` reads a guard stage that ran red as one whose failures are among the failing
    ids. That holds only for a run that went to its end and lists them; a timeout, a crash or a
    collection error that interrupted the run gave no verdict on the guards it never reached.
    "always" goes to ``unran`` then, so the selection alone cannot make the run baseline-red."""
    finished = guards.code == 0 or (guards.code == TESTS_FAILED and failed_tests(guards.output))
    if not guards.ran or not finished:
        unran.add("always")
    return replace(red, out=guards.output or guards.reason, err="")


_STAGE_NAMES = {
    "hooks": "the non-test hooks",
    "selected": "the selected tests",
    "always": "the always-run guards",
}


def _say_what_ran(scope, unran: set[str] = frozenset()) -> None:
    """Make the scope's ``why`` (the line the gate records) say what ran, not what was planned:
    a failed hook stage stops the test stages, failed guards end the run, and a selected scope
    that ran no test must not read as 'selected N files'. The guards run after a selection that
    failed, so what they said is told beside it."""
    order = ("hooks", "selected", "always")
    asked = [
        "hooks",
        *(
            label
            for label, cmd in (("selected", scope.command), ("always", scope.always_command))
            if cmd
        ),
    ]
    bad = next((st for st in order if st in scope.ok and not scope.ok[st]), "")
    if not bad:
        return
    notrun = [_STAGE_NAMES[st] for st in asked if st not in scope.ok]
    verb = "could not run" if bad in unran else "failed"
    scope.why += f"; {_STAGE_NAMES[bad]} {verb}" + (
        f", so {' and '.join(notrun)} did not run" if notrun else ""
    )
    if bad == "selected" and "always" in scope.ok:
        said = "passed" if scope.ok["always"] else "failed"
        said = "gave no verdict" if "always" in unran else said
        scope.why += f"; {_STAGE_NAMES['always']} {said}"
