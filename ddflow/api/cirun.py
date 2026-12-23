"""`ddflow ci run`, and the `ddflow_ci` tool: run the CI parity checks and record the item's
`ci` gate from the run (a separate module from `api.ci`, which `merge` imports, because
recording goes through `api.gates`, which imports `merge`)."""

from __future__ import annotations

import os
import time
from dataclasses import replace
from pathlib import Path

from ..adapters import fsio
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.git import GitError
from ..core import outcome as O
from ..core.globs import match
from ..infra import worktree as W
from ..services import ci as CI
from ..services import ci_marker as CM
from ..services import deferred as D
from ..services import mainwatch as MW
from ..services.ci import admission as AD
from ..services.ci import deferred_run as DR
from ..services.ci import failed_first as FF
from ..services.ci import member_probe as MP
from ..services.ci import member_report as MR
from ..services.ci import outlog as OL
from ..services.ci.scratch import merge_tree
from ..services.flakes import failed_tests
from ..services.gates import baseline as BL
from ..services.gates import runner as GR
from ..services.gates import suite_shape as SS
from ..services.gates.branch_held import off_branch
from ..services.gates.defs import GateDef
from ..services.gates.handrecord import CI_RUN
from ..services.red_proof_exec import _ignores_paths
from ..services.schedule import record_count_cadence
from ._base import _load
from .ci import lease_tick, status
from .cirun_deferred import SuiteRun, failure_of, record_deferred_outcome, record_unavailable
from .cirun_marker import in_flight
from .cirun_marker import suite_class as _suite_class
from .gates import Evidence, record

#: Set by `gate run` in the environment of the command it runs: the gate that will record
#: the outcome itself, so a nested `ddflow ci run` must not record it a second time.
IN_GATE_ENV = "DDFLOW_RUNNING_GATE"


def _item_here(st, ref: str, called_from: Path | None, repo: Path) -> str:
    """The item this `ci run` is about: the item id given as the ref, else the live item
    whose worktree the caller stands in (when the ref is that tree's own HEAD), else ""."""
    if ref in st.items:
        return ref
    if called_from is None:
        return ""
    # not `W.current`: an item's tree is still its own when detached
    top = W.git(called_from, "rev-parse", "--show-toplevel")
    here = Path(top.out).resolve() if top.ok else None
    if here is None or here == repo.resolve() or _standing_head(repo, here) is None:
        return ""  # no tree, the primary, or another repository put at a recorded path
    # Only a run of THIS tree's own commit is a run for its item (the CLI passes HEAD's sha).
    if ref not in ("", "HEAD") and W.rev(repo, ref) != W.rev(here, "HEAD"):
        return ""
    stored = W.store_path(repo, here)
    for it in st.items.values():
        if not it.removed and it.lease is not None and (it.worktree or "") == stored:
            return it.id
    return ""


def held_item(repo: Path, agent: str, where: Path | None) -> str:
    """The item this caller is working on when it stands in no item's tree: the one live
    lease ``agent`` holds that has a branch to test (a claim without a worktree has none),
    else "" (none, or several -- then the tree decides, as before).
    A caller standing in a tree that is an item's own keeps that tree's HEAD, and so does a
    gate's command: `gate run <item> ci` runs in the tree it was given (recognised as an
    item's or not), whatever else the caller holds (B-gate-run-ci-wrong-tree)."""
    if not agent:
        return ""
    # Any gate, not just ci (unlike the recording guard in run()): every gate command runs
    # inside the tree of the item it is a gate for.
    if os.environ.get(IN_GATE_ENV):
        return ""
    _log, cfg, st = _load(repo, agent)
    now = time.time()
    held = [
        it.id
        for it in st.items.values()
        if not it.removed and it.branch and it.lease is not None
        and it.lease.holder == agent and it.lease.live(now, cfg.lease.grace_s)
    ]  # fmt: skip
    if len(held) != 1:
        return ""
    if where is not None and _item_here(st, "HEAD", where, repo):
        return ""
    return held[0]


def _note_unmeasured_baseline(
    item: str, data: dict, checks=(), *, in_ci_gate: bool = False
) -> None:
    """Say, in ``failing_ids_note``, that this run did not measure whether its failing tests
    also fail on the base (Bceb05b8015): only `gate run <id> ci` measures it, and only when the
    tests alone failed (a failing lint/build/secrets check stops the measurement)."""
    if not item or not data.get("failing_ids") or in_ci_gate:
        return  # `gate run ci` measures the baseline itself
    if any(not c.ok and not BL.test_check(c) for c in checks):
        note = (
            "baseline not measured: fix the failing non-test check first; then `ddflow gate "
            f"run {item} ci` checks whether the failing tests fail on the base too"
        )
    else:
        note = (
            f"baseline not measured: `ddflow gate run {item} ci` checks whether these tests "
            "fail on the base too (a baseline-red ci is recorded partial)"
        )
    data["failing_ids_note"] = "; ".join(filter(None, (data.get("failing_ids_note"), note)))


def _record_gate(repo: Path, item: str, res: CI.Result, agent: str, called_from, data: dict) -> str:
    """Record the item's `ci` gate from this run, as `gate run ci` does. Returns "" when it
    was recorded, else why not (never raises: the run's own verdict stands)."""
    outcome = {"passed": "passed", "failed": "failed"}.get(res.status, "unavailable")
    note = f"ddflow ci run on {res.sha[:12] or 'the branch'}" + (
        f" merged with {res.merged_with}" if res.merged_with else ""
    )
    if data.get("output_log"):
        note += f"; full output: {data['output_log']}"
    if data.get("corrections_unavailable"):
        note += f"; ruff drift auto-fix unavailable: {data['corrections_unavailable']}"
    elif corrections := data.get("corrections"):
        fixed = ", ".join(corrections.get("reformatted", []) + corrections.get("fixed", []))
        note += (
            f"; ruff drift auto-corrected: {fixed}"
            if fixed
            else "; ruff drift not auto-correctable"
        )
    out = record(
        repo,
        item,
        "ci",
        outcome=outcome,
        reason="" if outcome == "passed" else res.reason or f"ci {outcome}",
        evidence=Evidence(
            note=note,
            command=res.command,
            exit_code={"passed": 0, "failed": 1}.get(res.status, 2),
            ci_scope=res.scope or None,
            ci_run=res.run or None,
            waited_s=res.waited_s,
            elapsed_s=res.elapsed_s,
            ran_by=CI_RUN,
            failing_ids=data.get("failing_ids"),
        ),
        agent=agent,
        called_from=called_from,
    )
    return "" if out.ok else out.reason


def _standing_head(repo: Path, called_from: Path) -> str | None:
    """HEAD of the tree of ``repo`` that ``called_from`` lies in, on a branch or detached
    (`W.current` reports no detached tree: B-ci-run-detached-head-tests-main); None when it
    lies in none (another repository too), "" when git cannot read it or its HEAD."""
    try:
        if W.repo_root(called_from).resolve() != W.repo_root(repo).resolve():
            return None
    except GitError:  # git cannot open it: a registered tree of ``repo`` still has no known HEAD
        here = called_from.resolve()
        listed = W.list_worktrees(repo)  # empty: the registry could not be read, not "none"
        trees = (Path(t["worktree"]).resolve() for t in listed if "worktree" in t)
        return "" if not listed or any(here.is_relative_to(t) for t in trees) else None
    return W.rev(called_from, "HEAD") or ""


def _branch_tip(repo: Path, st, item: str) -> tuple[str, str]:
    """``(branch, head)`` a run for ``item`` must hold: ``("", "")`` for none (merged, a phase,
    no branch), head "" for a recorded branch git cannot resolve."""
    it = st.items.get(item)
    if it is None or not it.branch or it.merged_sha or it.kind == "phase":
        return "", ""
    return it.branch, W.rev(repo, it.branch) or ""


def _hold_to_the_branch(repo: Path, held: tuple[str, str], res: CI.Result) -> None:
    """A verdict about a commit without the item's branch head is unavailable
    (Bci-tested-base)."""
    branch, tip = held
    if not branch or res.status not in ("passed", "failed"):
        return
    tested = res.run.get("tested_sha", "")
    if why := off_branch(repo, branch, tip, tested, failed=res.status == "failed"):
        res.status, res.reason = "unavailable", why


def _keep_output(repo: Path, cfg, res: CI.Result, item: str, log_to: Path | None) -> str:
    """The durable log of this run's whole output (`ci.outlog`), as a repo-relative path, or "":
    the file ``log_to`` names (the merge queue's own, kept for a run that did not pass, empty
    too: a log that says so) else the one `[ci].keep_log` asks for."""
    if log_to is not None:
        return "" if res.ok else OL.keep(repo, cfg, res.output, to=log_to)
    if OL.wanted(cfg, res.ok, res.output):
        return OL.keep(repo, cfg, res.output, subject=item)
    return ""


def output_logs(
    repo: Path, *, ref: str = "", agent: str = "", where: Path | None = None
) -> O.Outcome:
    """The `ddflow_ci` action `log`: the newest kept ci output logs of an item (default the item
    the caller holds, else the runs that belong to no item)."""
    _log, cfg, st = _load(repo, agent)
    item = ref if ref in st.items else ("" if ref else held_item(repo, agent, where))
    if ref and not item and ref != OL.NO_ITEM:
        return O.refused(
            "ci.log", f"{ref!r} is no item: name an item id (none: the runs of no item)"
        )
    return O.ok("ci.log", item=item, keep_log=cfg.ci.keep_log, logs=OL.newest(repo, item))


def _auto_fix_ruff(repo: Path, cfg, st, item: str, res: CI.Result, data: dict) -> None:
    """The `[ci].ruff_autofix` auto-correction (DX-ci-ruff-gate): when this failed item run's
    failing checks are the pre-commit ruff hooks, run `ruff format` + `ruff check --fix` over
    the changed Python files in the item's own worktree and record the corrections in ``data``."""
    if not item or not cfg.ci.ruff_autofix:
        return
    ruff = CI.failing_ruff(res.checks)
    if not ruff:
        return
    it = st.items.get(item)
    if it is None or not getattr(it, "worktree", ""):
        return
    root = W.load_path(repo, it.worktree)
    if not root.is_dir():
        return
    # Own edits only (three-dot, B-autoformat-stages-outside-lease) AND within the item's
    # lease globs: a file ``sha`` edited outside its declared globs must not be reformatted.
    owned = [
        f
        for f in CI.changed_python(repo, res.sha, res.merged_with, own=True)
        if any(match(f, g) for g in it.globs)
    ]
    ready = CI.auto_fix(root, owned)
    if ready.get("unavailable"):
        data["corrections_unavailable"] = ready["unavailable"]
    elif ready:
        data["corrections"] = {"ruff": ruff, **ready}


def _marker_lines(data: dict, res, cfg=None) -> None:
    """The scope, run and details lines a ci gate reads from the printed output."""
    if res.scope:
        data["scope_line"] = CM.marker_line(res.scope)
    if res.run:
        data["run_line"] = CM.run_line(res.run)
    cap = cfg.ci.details_max_chars if cfg is not None else CM.DETAILS_MAX_CHARS
    if line := CM.details_line((res.failures or {}).get("failed_details"), cap):
        data["details_line"] = line


def _keep_failing_ids(repo: Path, res) -> dict:
    """The evidence caps the list of failing tests; the whole one is kept aside (read by
    `gate_baseline` to measure a red ci against the base), with a note when it cannot be."""
    if res.ok or not res.failures:
        return {}
    everyone = [f["id"] for f in failed_tests(res.output)]
    out: dict = {}
    if len(everyone) > len(res.failures.get("failed_tests") or ()):
        out["failed_tests_total"] = len(everyone)
    # The failing test ids are kept aside even when a NON-TEST check (a lint, build or secrets
    # check) failed beside red tests: the baseline_split must still measure those tests on the
    # base to say "tests would be accepted" (Ba17fabe249). The non-test check is named in the
    # note; it never stops the list from being kept.
    non_test = [c.id for c in res.checks if not c.ok and not BL.test_check(c)]
    kept = BL.write_full(repo, res.sha, everyone)
    if kept:
        out["failing_ids"] = kept
    notes: list[str] = []
    if non_test:
        notes.append(f"a check other than the tests also failed ({', '.join(non_test)})")
    if not kept:
        notes.append(f"not kept: no sha ({res.sha!r}) or no ids ({len(everyone)})")
    if notes:
        out["failing_ids_note"] = "; ".join(notes)
    return out


def _item_ref(repo: Path, it) -> tuple[str, str]:
    """``(ref, why)``: what ``ddflow ci run <item id>`` checks. The item's branch while it
    exists; once the merge deleted it, the commit the item landed as; else why there is none."""
    if it.merged_sha and W.rev(repo, it.merged_sha):  # what landed outranks a leftover branch
        return it.merged_sha, ""
    if it.branch and W.rev(repo, it.branch):
        return it.branch, ""
    if it.merged_sha:
        return "", f"{it.id} merged as {it.merged_sha[:12]}, which this clone does not have"
    gone = f"its branch {it.branch!r} is gone" if it.branch else "it has no branch"
    return "", f"{it.id} is not merged and {gone}: name a commit with --ref"


def _measured(log, cfg, full: bool, command: str) -> list[float]:
    """What past runs measured, for a run that may be selected; the whole suite and a command
    named here take no part in the suite-slot decision (`ci.admission`)."""
    return [] if full or command else AD.measured_rates(log.read_all(), cfg)


def _should_record_item_gate(
    item: str, command: str, in_ci_gate: bool, full: bool, record_full: bool
) -> bool:
    """Record an item ci run, including an explicitly requested full item run.

    An implicit full integration cadence run is kept out of the item's gate.
    """
    return bool(item and not command and not in_ci_gate and (not full or record_full))


def _checked(  # noqa: PLR0913, PLR0917 -- `CI.run`'s keyword list, threaded as-is
    repo: Path,
    cfg,
    st,
    log,
    item: str,
    ref: str,
    base: str,
    command: str,
    timeout_s: int | None,
    full: bool,
    klass: str | None = None,
) -> CI.Result:
    """`CI.run` for ``ref``, with the item's previously failed tests ordered first
    (`[suites].failed_first`; not for a named command) and what that showed -- the ids put first
    and the time to the first failure -- added to the scope the evidence records."""
    plan = FF.Plan() if command or not item else _failed_first_plan(repo, cfg, st, item, ref, base)
    with FF.session(plan) as ff:
        res = CI.run(
            repo, cfg, ref=ref, base=base, command=command, timeout_s=timeout_s or 0,
            for_item=True, full=full, tick=lease_tick(log, cfg, st, item),
            rates=_measured(log, cfg, full, command), extra_env=ff.env, klass=klass,
        )  # fmt: skip
        if res.scope and (found := ff.outcome()):  # an item's run always plans a scope
            res.scope = {**res.scope, **found}
    return res


def run(
    repo: Path,
    *,
    ref: str = "HEAD",
    base: str = "",
    command: str = "",
    agent: str = "",
    called_from: Path | None = None,
    timeout_s: int | None = None,
    log_to: Path | None = None,
    full: bool = False,
    record_full: bool = True,
) -> O.Outcome:
    """Run the CI command on `ref` merged with `base`. 0 passed, 1 failed, 2 could not run.

    Run for an item (its id as the ref, or from the worktree of a live item) it records the
    item's `ci` gate with the commit it ran against, as `gate run <id> ci` does -- unless it
    is being run BY that gate, which records the outcome itself. ``log_to`` receives the whole
    output of the command (the integrator keeps it for a parked entry). An item's run takes
    only the tests its change reaches (`[ci].tests_scope`, D-test-economy-r2); ``full`` (the
    integrator's batch, `--full`) takes the whole suite. A ref that is no item (a bare sha, a
    branch whose item is gone) takes the selected tests too: the selection needs only the diff
    against the base (B-ci-selected-runs-full-suite); it just records no gate."""
    log, cfg, st = _load(repo, agent)
    # 0 is "no per-run limit" (the integrator passes its own, possibly 0); only a real one is bounded
    if timeout_s and not 0 < timeout_s <= cfg.gates.max_run_timeout_s:
        return O.refused(
            "ci",
            f"--timeout {timeout_s} is outside 1..{cfg.gates.max_run_timeout_s} seconds "
            f"([gates].max_run_timeout_s bounds a per-run timeout)",
        )
    if ref in ("", "HEAD") and called_from is not None:  # the caller's tree, not the primary
        if (head := _standing_head(repo, called_from)) == "":
            why = f"the HEAD of {called_from} cannot be read, so it was not tested"
            return O.nothing("ci.run", why, status="unavailable")
        ref = head or ref
    item = _item_here(st, ref, called_from, repo)
    if ref in st.items:  # an item id names its branch, or the commit it landed as
        ref, why = _item_ref(repo, st.items[ref])
        if why:
            return O.nothing("ci.run", why, status="unavailable")
    in_ci_gate = (nested := os.environ.get(IN_GATE_ENV, "")) == "ci"
    held = _branch_tip(repo, st, item)  # before the run: a later commit is another run's
    records = _should_record_item_gate(item, command, in_ci_gate, full, record_full)
    try:
        with in_flight(repo, cfg, item, nested, log, timeout_s, records, held_item):
            res = _checked(repo, cfg, st, log, item, ref, base, command, timeout_s, full,
                           klass=_suite_class(st, item))  # fmt: skip
    except KeyboardInterrupt:
        if not in_ci_gate:
            raise
        # A nested CI run can report its own interruption. An arbitrary shell exit 130
        # cannot prove that any signal was delivered.
        return O.nothing("ci.run", "CI was interrupted before a verdict", status="unavailable")
    _hold_to_the_branch(repo, held, res)
    if res.output:  # the printed and recorded tail is `[ci].tail_chars` long
        res.output_tail = OL.tail_of(res.output, cfg)
    data = res.as_data()
    if kept := _keep_output(repo, cfg, res, item, log_to):
        data["output_log"] = kept
    data.update(_keep_failing_ids(repo, res))
    _note_unmeasured_baseline(item, data, res.checks, in_ci_gate=in_ci_gate)
    _marker_lines(data, res, cfg)
    _auto_fix_ruff(repo, cfg, st, item, res, data)
    if records:
        why = _record_gate(repo, item, res, agent, called_from, data)
        data["recorded"] = {
            "item": item,
            "gate": "ci",
            "ok": not why,
            **({"why": why} if why else {}),
        }
    if res.ok:
        if full:  # the periodic full-suite pass a phase close reads (schedule.phase_full_suite)
            record_count_cadence(
                log,
                st,
                "integration_tests",
                evidence={"note": f"ci run --full on {ref}", "sha": res.sha},
            )
        return O.ok("ci.run", **data)
    if res.status == "failed":
        return O.Outcome(kind="ci.run", data=data, exit=O.FAIL, reason=res.reason)
    return O.nothing("ci.run", res.reason, **data)


def _touched(repo: Path, cfg, ref: str, base: str) -> list[str]:
    """The files the change under test touches: ``ref`` against ``base`` (default `[ci].base`,
    else the repository's default branch), [] when git cannot say."""
    sha = W.rev(repo, ref)
    named = base or cfg.ci.base or W.default_branch(repo)
    if not sha or not named:
        return []
    out = W.git(repo, "diff", "--name-only", f"{named}...{sha}")
    return [ln for ln in out.out.splitlines() if ln.strip()] if out.ok else []


def _failed_first_plan(repo: Path, cfg, st, item: str, ref: str, base: str) -> FF.Plan:
    """What the next `ci run` of ``item`` puts first (`[suites].failed_first`): its last failed
    ids, then the tests of the files its change touches."""
    if not cfg.suites.failed_first:
        return FF.Plan()
    ids = FF.previous_failing_ids(
        repo, st.items.get(item), cfg.suites.failed_first_max_ids, BL.read_full
    )
    return FF.Plan(ids=tuple(ids), files=tuple(_touched(repo, cfg, ref, base)))


def failed_first(repo: Path, *, ref: str = "", agent: str = "") -> O.Outcome:
    """The `ddflow_ci` action `failed-first`: the test ids (and touched files) the next `ci run`
    of ``ref`` (an item id; default the item the caller holds) would run first."""
    _log, cfg, st = _load(repo, agent)
    item = ref if ref in st.items else held_item(repo, agent, None)
    if not item:
        return O.nothing("ci.failed-first", "name an item id: no item is held here")
    it = st.items[item]
    sha = it.branch if it.branch and W.rev(repo, it.branch) else ""
    plan = _failed_first_plan(repo, cfg, st, item, sha, "")
    return O.ok(
        "ci.failed-first",
        item=item,
        enabled=bool(cfg.suites.failed_first),
        ids=list(plan.ids),
        files=list(plan.files),
        max_ids=cfg.suites.failed_first_max_ids,
    )


def deferred(repo: Path, *, run: bool = False, agent: str = "") -> O.Outcome:
    """The `ddflow_ci` action `deferred`: the merges awaiting the scheduled whole-suite run and,
    with ``run`` (or when one is due), the run itself (CI-main-deferred-full). The suite is the
    project's own unit_tests command, read through the `[test_runner]` adapter."""
    _log, cfg, _st = _load(repo, agent)
    store = DR.store_for(repo)
    now = CLOCK.wall()
    interval, wait = cfg.ci.full_suite_interval_s, cfg.ci.full_suite_max_wait_s
    try:
        DR.rebuild_if_on(cfg, store, _st.items, now=now)  # the gates are the record
        pending = store.requests()
    except (OSError, ValueError) as err:  # could not run, not "nothing awaits": exit 2
        return O.nothing(
            "ci.deferred",
            f"the deferred-run store cannot be read now ({err})",
            enabled=interval > 0,
        )
    info = {
        "enabled": interval > 0,
        "pending": [r.item for r in pending],
        "line": DR.awaiting_line(pending, now=now, max_wait_s=wait),
        "interval_s": interval,
        "max_wait_s": wait,
    }
    if not run and not pending:
        return O.ok("ci.deferred", ran=False, why="no merge awaits a full run", **info)
    suite = DR.suite_of(repo, cfg)
    command, gdef, runner = suite.command, suite.gate, suite.runner
    head = W.rev(repo, MW.base_branch(repo, cfg))
    is_ancestor = lambda sha: W.git(repo, "merge-base", "--is-ancestor", sha, head).ok  # noqa: E731
    if not command or not head:
        return O.nothing("ci.deferred", "no unit_tests command or no base branch to test", **info)
    if not SS._runs_whole_suite(gdef):  # a narrowed command would settle merges on a partial run
        return O.nothing(
            "ci.deferred", "the unit_tests command is narrowed, not a whole suite", **info
        )
    suite_run = SuiteRun(repo, cfg, head, runner)
    suite_run.before = {b.id: failure_of(b) for b in _st.bugs.values() if b.open}

    def execute(cmd: str, env):
        with merge_tree(repo, head, "") as (tree, why):
            if tree is None:
                return "unavailable", {"reason": str(why)}, ""
            gate = GateDef(
                id="deferred_full", command=cmd, env=dict(env), timeout_s=DR.budget_s(cfg)
            )
            if runner is not None and _ignores_paths(gate, tree, runner):
                # the head's config leaves tests out: a pass would settle merges on a partial run
                return "unavailable", {"reason": "the test config of the head ignores tests"}, ""
            outputs: list[str] = []  # of this run of the command alone
            with fsio.TemporaryDirectory(prefix="ddflow-deferred-") as tmp:
                report = Path(tmp) / "report"  # outside the tree: the suite must not see it
                extra = runner.report_env(env, report) if runner is not None else {}
                outcome, ev = GR.run_command_gate(
                    replace(gate, env={**env, **extra}),
                    tree,
                    cfg=cfg,
                    keep_output=lambda out: outputs.append(out) or "",
                )
                if report.is_file():
                    suite_run.report = report.read_text(encoding="utf-8", errors="replace")
            suite_run.keep(outcome, ev, "".join(outputs))
            return outcome, ev, suite_run.output

    def search(failing):
        oldest = D.covered(pending, is_ancestor)
        base = W.rev(repo, f"{oldest[0].sha}^") if oldest else ""
        member = MP.command_runner(command, cfg, timeout_s=0)
        cap = cfg.ci.full_suite_probe_max
        if not base or cap <= 0:
            why = (
                "no search: [ci].full_suite_probe_max is 0"
                if cap <= 0
                else "no search: no commit before the oldest pending merge"
            )
            return suite_run.searched(MP.Culprit(MP.UNAVAILABLE, why, suspects=()))
        found = D.default_search(repo, base, oldest, cap, member, cfg.ci.tail_chars)(failing)
        return suite_run.searched(found)

    landed = {r.item: r.sha for r in pending}  # each covered request's own landing

    def record_item(item: str, state: str, verdict) -> None:
        record_deferred_outcome(repo, item, state, verdict, agent, landed.get(item, ""))

    result = DR.tick(
        now=now,
        store=store,
        interval_s=interval,
        max_wait_s=wait,
        idle=DR.suite_idle(cfg),
        command=command,
        env=suite.env,
        runner=runner,
        is_ancestor=is_ancestor,
        execute=execute,
        search=search,
        record=record_item,
        file_bug=lambda plan: suite_run.file_bug(plan, agent),
        absorb=lambda failing, suspects: suite_run.absorb(failing, suspects, agent),
        bug_cap=cfg.ci.full_suite_bug_max,
        force=run,
        backoff_s=cfg.ci.full_suite_backoff_s,
        clock=CLOCK.wall,
        credit=lambda: suite_run.credit(agent),
    )
    state = result.verdict.state if result.verdict else ""
    after = store.requests()  # what still awaits a run now, not before this one
    info = {
        **info,
        "pending": [r.item for r in after],
        "line": DR.awaiting_line(after, now=now, max_wait_s=wait),
    }
    data = {
        "ran": result.ran,
        "state": state,
        "why": result.why,
        "covered": list(result.covered),
        "items": dict(result.verdict.items) if result.verdict else {},
        "bugs": [b.title for b in result.bugs],
        "sighted": suite_run.sighted,
        "reopened": suite_run.reopened,
        "closed": suite_run.closed,
        "held": suite_run.held,
        "uncredited": suite_run.uncredited,
        "output_log": suite_run.log,
        "blocked_probes": MR.rows(result.verdict.probes_run, cfg.ci.tail_chars)
        if result.verdict
        else [],
        **info,
    }
    if state == D.UNAVAILABLE:
        record_unavailable(_log, result.why, suite_run.log)  # the reason survives the run
    # Exit codes mean what they say: a run that failed is 1, one that could not tell is 2.
    if state == D.FAILED:
        return O.failed("ci.deferred", result.why or "the deferred whole-suite run failed", **data)
    if state == D.UNAVAILABLE:
        return O.nothing("ci.deferred", result.why or "the deferred run was unavailable", **data)
    return O.ok("ci.deferred", **data)


def _read_action(
    repo: Path,
    action: str,
    *,
    ref: str,
    base: str,
    command: str,
    full: bool,
    timeout_s: int | None,
    agent: str,
    called_from: Path | None,
) -> O.Outcome | None:
    """The `ddflow_ci` actions that do not run the checks (None: not one of them)."""
    stray = bool(base or command or timeout_s is not None)
    if action == "failed-first":
        if stray or full:
            return O.refused("ci", "base, command, full and timeout are for action=run")
        return failed_first(repo, ref=ref, agent=agent)
    if action == "log":
        if stray or full:
            return O.refused("ci", "base, command, full and timeout are for action=run")
        return output_logs(repo, ref=ref, agent=agent, where=called_from)
    if action == "deferred":
        if stray or ref:
            return O.refused("ci", "base, command, ref and timeout are for action=run")
        return deferred(repo, run=full, agent=agent)
    if action == "status":
        if stray or ref not in ("", "HEAD"):
            return O.refused("ci", "ref, base, command and timeout are for action=run")
        return status(repo, agent=agent)
    return None


def ci_tool(
    repo: Path,
    *,
    action: str = "status",
    ref: str = "",
    base: str = "",
    command: str = "",
    agent: str = "",
    called_from: Path | None = None,
    full: bool = False,
    timeout_s: int | None = None,
) -> O.Outcome:
    """The `ddflow_ci` tool: action run | status | failed-first | log | deferred. ``ref`` empty is no ref (the held item's
    branch, Be81c39acb8); a ref named, `HEAD` included, is taken at its word (B8f41346d9f)."""
    if action == "run":
        explicit_ref = bool(ref)
        if not ref:
            ref = held_item(repo, agent, called_from)
        return run(
            repo,
            ref=ref or "HEAD",
            base=base,
            command=command,
            agent=agent,
            called_from=called_from,
            full=full,
            timeout_s=timeout_s,
            record_full=explicit_ref,
        )
    got = _read_action(
        repo, action, ref=ref, base=base, command=command, full=full, timeout_s=timeout_s,
        agent=agent, called_from=called_from,
    )  # fmt: skip
    if got is not None:
        return got
    return O.refused(
        "ci", f"unknown action {action!r}: run | status | failed-first | log | deferred"
    )
