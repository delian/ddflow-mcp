"""The use cases of `ddflow tests --run`, `--failed` and `--show` (core: `services.testrun`)."""

from __future__ import annotations

import shlex
from pathlib import Path

from ..core import outcome as O
from ..infra import worktree as W
from ..services import testrun as T
from ..services.gates.testcmd import suggested_test_command
from ._base import _load
from .ci import lease_tick
from .operations import _caller_tree

_KIND = "tests.run"


def run_tests(
    repo: Path,
    *,
    item: str = "",
    where: Path | None = None,
    base: str = "",
    agent: str = "",
    failed: bool = False,
    record: str = "",
) -> O.Outcome:
    """Run the tests of the item's tree (else the caller's), or only the last failures."""
    log, cfg, st = _load(repo, agent)
    tree = _caller_tree(repo, where)
    if item:
        it = st.items.get(item)
        if it is None:
            return O.failed(_KIND, f"no such item {item!r}")
        if it.worktree:
            tree = W.load_path(repo, it.worktree)
        base = base or it.base
    command, timeout_s = T.configured(repo, cfg)
    key = T.key_of(item, tree)
    if failed:
        plan = T.rerun_plan(cfg, tree, T.last_run(repo, key))
    else:
        try:
            base = base or cfg.worktree.base_ref or W.default_branch(W.repo_root(tree))
        except W.GitError as exc:
            return O.failed(_KIND, f"{tree} is not a git checkout: {exc}")
        plan = T.plan(cfg, tree, base, command)
    if plan.refused or plan.nothing:
        return _no_run(repo, cfg, plan, command, item, tree)
    if cfg.test.detach_after_s and not record:
        run = _detached(repo, cfg, tree, key, plan, timeout_s, item=item, base=base, agent=agent)
    else:
        # A long run keeps the caller's own lease on the item alive.
        tick = lease_tick(log, cfg, st, item)
        on_tick, tick_s = tick if tick else (None, 0)
        run = T.execute(
            repo, cfg, tree, key, plan, timeout_s,
            on_tick=on_tick, tick_s=tick_s, run_id=record,
        )  # fmt: skip
    text = T.answer(cfg, run, T.output_of(repo, run))
    # The answer is the text; the rest is what a script steers by. The run is stored whole.
    data = {
        "id": run.id,
        "status": run.status,
        "scope": run.scope,
        "failures": len({f["id"] for f in run.failures}),
    }
    if why := _unread(run):
        text = f"{text}\n{T.instruction(cfg, repo, why, run.command, item)}"
    data["text"] = text
    # Only a run ddflow can read is a success. A command that exited 0 and named no test is
    # exit 2, "could not tell" (operator, Q8d4c772c23): never the 0 a script takes for a pass.
    if run.status == T.PASSED:
        return O.ok(_KIND, **data)
    if run.status == T.FAILED:
        return O.failed(_KIND, T.headline(run), **data)
    return O.nothing(_KIND, T.headline(run), **data)


def _detached(
    repo: Path, cfg, tree: Path, key: str, plan: T.Plan, timeout_s: int,
    *, item: str, base: str, agent: str,
) -> T.Run:  # fmt: skip
    """Run it in a process of its own and wait up to `[test].detach_after_s` for the result."""
    argv = ["tests", "--failed" if plan.scope == "failed" else "--run"]
    argv += (["--item", item] if item else []) + (["--base", base] if base else [])
    run = T.Run(T.new_id(), key, T.RUNNING, plan.command, plan.base_command, plan.scope)
    T.detach(repo, cfg, tree, run, argv, agent, timeout_s)
    return T.wait_for(repo, run.id, cfg.test.detach_after_s) or run


def _no_run(repo: Path, cfg, plan: T.Plan, command: str, item: str, tree: Path) -> O.Outcome:
    """A refusal, or why there is nothing to run; with the instruction where ddflow is the
    one that cannot."""
    if plan.refused:
        return O.refused(_KIND, plan.refused, text=plan.refused)
    data = {}
    if not command or "cannot narrow" in plan.nothing or "narrowed" in plan.nothing:
        data["instruction"] = T.instruction(cfg, repo, plan.nothing, command, item)
    hint = "" if command else suggested_test_command(tree)
    if hint:  # proposed from the project's files, never run unasked
        data["suggested"] = (
            f"for this project: ddflow config --set gate.unit_tests.command {shlex.quote(hint)}"
        )
    said = [f"tests: {plan.nothing}", data.get("suggested", ""), data.get("instruction", "")]
    text = "\n".join(filter(None, said))
    return O.nothing(_KIND, plan.nothing, text=text, **data)


def _unread(run: T.Run) -> str:
    """Why ddflow's reading of this run is not enough, "" when it is."""
    if run.status == T.EXIT_ZERO:
        return "the runner reports no per-test results"
    if run.status == T.FAILED and not run.failures:
        return "its output names no failing test"
    if run.status == T.UNAVAILABLE:
        return f"the command could not run ({run.reason})"
    return ""


def show_run(repo: Path, run_id: str, *, ids: str = "", agent: str = "") -> O.Outcome:
    """A stored run's detail, without running anything."""
    _log, cfg, _st = _load(repo, agent)
    run = T.find_run(repo, run_id)
    if run is None:
        return O.failed(_KIND, f"no stored test run {run_id!r}")
    chosen = [i.strip() for i in ids.split(",") if i.strip()]
    return O.ok(_KIND, id=run.id, text=T.details(cfg, run, T.output_of(repo, run), chosen))
