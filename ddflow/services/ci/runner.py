"""The CI run: resolve the command, merge the branch's tree, and run the checks there.

Split out of ``ddflow/services/ci.py``: ``run`` and its stage machinery, from the suite
lock through the process, the scope evidence and the ``Result`` it settles on.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.env import DEFAULT as ENV
from ...config import Config
from ...infra import fsio
from ...infra import worktree as W
from .. import ci_scope as CS
from .. import durations as DU
from .. import suitelock as SL
from .. import workers as WK
from ..cmdrunner import TIMEOUT, CommandRunner, Declared
from ..flakes import failed_tests, failure_evidence
from ..gateenv import child_env
from ..pins import pin_files
from ..pins import regenerate as regenerate_pins
from ..pins_refresh_main import precheck_note
from . import admission as AD
from . import suite_scope as SUITE_SCOPE
from .owner_watchdog import owner_env
from .precommit import DEFAULT_COMMAND, PRE_COMMIT_CONFIG, PRE_PUSH_RUN, resolve_command
from .scratch import merge_tree
from .shell import scope_to_diff, tool_missing
from .types import CONFLICT, Check, Result

_HOOK_LINE = re.compile(r"^(?P<name>\S.*?)\.{3,}.*?\b(?P<status>Passed|Failed|Skipped)\s*$")
TAIL_CHARS = 4000
CHECK_DETAIL_CHARS = 2000  #: one failing hook's own output kept as its check detail
TESTS_FAILED = 1  #: pytest's exit when its tests ran to the end and some failed


def _killed(p) -> bool:
    """Whether ``p`` ran and was killed by a signal: the OS reports a negative return code
    (e.g. -15 for SIGTERM), which is no verdict (B512a5d7f35)."""
    return p.code is not None and p.code < 0


def parse_checks(output: str) -> list[Check]:
    """Per-hook results from pre-commit's report ("ruff check ......... Failed").

    A failing hook's ``detail`` is the output pre-commit printed for it -- the lines after
    its "Failed" line and before the next hook's line -- kept so a red merge's cause can be
    read back (B-post-merge-ci-failure-carries-no-detail)."""
    checks = []
    failed: Check | None = None
    lines: list[str] = []
    for line in output.splitlines():
        # Hook result lines are flush-left; a hook's own output is indented, so an
        # indented output line that merely ends in the status word is output, not a boundary.
        m = _HOOK_LINE.match(line)
        if m:
            if failed is not None:
                failed.detail = _check_detail(lines)
            failed = None
            lines = []
            if m["status"] != "Skipped":
                check = Check(m["name"].strip(), m["status"] == "Passed")
                checks.append(check)
                failed = check if m["status"] == "Failed" else None
        elif failed is not None:
            lines.append(line)
    if failed is not None:
        failed.detail = _check_detail(lines)
    return checks


def _check_detail(lines: list[str]) -> str:
    """The tail of a failed hook's own output, capped, for its check's ``detail``."""
    kept = [ln.strip() for ln in lines if ln.strip()]
    return "\n".join(kept)[-CHECK_DETAIL_CHARS:]


def _merge_base(
    repo: Path, cfg: Config, base: str, cmd: str, sha: str
) -> tuple[str, Result | None]:
    """(the ref to merge ``sha`` with, None); or ("", why that ref cannot be used)."""
    named = base or cfg.ci.base
    base = named or W.default_branch(repo)
    if W.git(repo, "rev-parse", "--verify", "--quiet", base).ok:
        return base, None
    remote = f"origin/{base}"  # origin/HEAD names a branch that may exist only as a remote ref
    if not named and W.git(repo, "rev-parse", "--verify", "--quiet", remote).ok:
        return remote, None
    return "", Result(
        "failed" if named else "unavailable",
        command=cmd,
        sha=sha,
        reason=f"base {base!r} is not a commit"
        + (" (misconfigured [ci].base or --base?)" if named else "")
        + ", so the merge result cannot be checked",
    )


def _merge_refused(cmd: str, sha: str, failure) -> Result:
    """The Result for a merge that yielded no tree: ``failed`` for a conflict, ``unavailable``
    when git could not do it at all."""
    status = "failed" if getattr(failure, "kind", "") == CONFLICT else "unavailable"
    return Result(status, command=cmd, sha=sha, reason=failure)


def _plan(cfg, repo, cmd, tree, sha, base, changed_from, *, full, override, for_item):
    """The check command scoped to ``tree``'s diff, and the scope an item's run plans in it
    (``_default_on_the_diff`` then ``CS.plan``). For a full-suite or named-command run both keep
    their defaults: the command as written, and no planned scope."""
    cmd = _default_on_the_diff(
        repo, cfg, cmd, tree, sha, base, changed_from, full=full, override=override
    )
    scope = None
    if for_item and not override:
        asked = "selected" if not full and cfg.ci.tests_scope == "selected" else "full"
        scope = CS.plan(cfg, tree, base, requested=asked)
    return cmd, scope


def run(  # noqa: PLR0913 -- one keyword per facet of a run, all keyword-only
    repo: Path,
    cfg: Config,
    *,
    ref: str = "HEAD",
    base: str = "",
    command: str = "",
    timeout_s: int = 0,
    for_item: bool = False,
    full: bool = False,
    changed_from: str = "",
    tick: tuple[Callable[[], None], float] | None = None,
    rates: Sequence[float] = (),
    extra_env: dict[str, str] | None = None,
    klass: str | None = None,
) -> Result:
    """Run the CI command on `ref` merged with `base` (default: the repo's default branch).
    ``timeout_s`` replaces `[ci].timeout_s` for this run when it is positive, and budgets the
    run only. The queue wait for the host suite slot is bounded by `[ci].suite_wait_s` and does
    not come off this budget: a run that queued near its limit must still get the whole timeout
    to run the checks (B4f35548c0a).

    ``for_item``: the run is one item's (D-test-economy-r2), so `[ci].tests_scope =
    "selected"` replaces the whole-suite hook by the tests the change reaches; ``full``
    (`ci run --full`, the merge queue's batch) always runs the whole suite.

    ``changed_from`` is the commit the change being checked began at, for the tripwire hooks of
    the default command (they run on that diff, not over every file): default ``base``.

    ``tick`` is (a callback, seconds): called that often while the command runs, on this thread:
    the caller renews its lease there (DX-long-op-renew).

    ``rates`` is what past runs measured (`admission.measured_rates`), for the decision whether
    a selected run takes the suite slot; none: the file count decides.

    ``extra_env`` is added to the environment of the command (the failed-first plugin's,
    `ci.failed_first`), after the merge-range variables.

    ``klass`` (default: read from the holder label by `[suites].class_patterns`) names the
    priority class this run queues as when it takes the host suite slot: a phase's closing
    full-suite run passes ``phase`` (DX-suite-queue-callers-pass-class); an item's run leaves
    it empty so a surrounding `suite_class("integrator")` block and a red-main fix's branch
    name still win."""
    repo = Path(repo)
    cmd, why = (command.strip(), "") if command.strip() else resolve_command(repo, cfg)
    if not cmd:
        return Result("unavailable", reason=why)
    if missing := tool_missing(cmd):
        return Result(
            "unavailable",
            command=cmd,
            reason=f"{missing!r} is not installed, so nothing was checked "
            f"(install it, e.g. `uv tool install pre-commit`, or set [ci].command)",
        )
    sha = W.rev(repo, ref)
    if not sha:
        return Result("unavailable", command=cmd, reason=f"{ref!r} is not a commit")
    base, refused = _merge_base(repo, cfg, base, cmd, sha)
    if refused is not None:
        return refused
    with DU.capturing(repo, cfg, gate="ci"):  # SEG-durations-record: the stages' junit is folded in
        return _settle(
            cfg,
            repo,
            sha,
            base,
            cmd,
            command=command,
            ref=ref,
            timeout_s=timeout_s,
            tick=tick,
            changed_from=changed_from,
            full=full,
            for_item=for_item,
            rates=rates,
            extra_env=extra_env,
            klass=klass,
        )


def _busy_result(cmd: str, sha: str, busy) -> Result:
    """The Result for a run the host suite slot could not take: a busy slot is a wasted wait, not
    a failed run, and it carries the seconds spent queued before giving up."""
    return Result(
        "unavailable", command=cmd, sha=sha, reason=str(busy),
        waited_s=round(busy.waited_s, 6),
    )  # fmt: skip


def _merged_once(repo, cfg, sha, base, cmd, decide):
    """Merge ``sha`` with ``base`` in a scratch tree and let ``decide(tree)`` say the outcome:
    a `Result` to return, or `None` for "take the suite slot". A refused merge and a busy suite
    slot become their `Result`s here, so no caller repeats that mapping."""
    try:
        with merge_tree(repo, sha, base, lambda: pin_files(repo, cfg)) as (tree, failure):
            if tree is None:
                return _merge_refused(cmd, sha, failure)
            return decide(tree)
    except SL.SuiteBusy as busy:
        return _busy_result(cmd, sha, busy)


def _settled_result(p, elapsed, out_prefix, waited, cmd, scope, sha, base, used) -> Result:
    """The settled `Result` of a run past its verdict: a timeout or a run that never started is its
    own Result, anything else is the command's Result, in both cases with the seconds it queued and
    the seconds the command itself ran."""
    if (unfinished := _unfinished(p, cmd, sha, scope)) is not None:
        unfinished.waited_s = waited
        # A run that never started "ran for 0 s" would read as a finished run with no
        # cost; only a TIMEOUT ran (for this many seconds). None means "no run" (B28537b615d).
        unfinished.elapsed_s = round(elapsed, 1) if p.kind == TIMEOUT else None
        return unfinished
    res = _result(p, out_prefix, cmd, sha, base, scope)
    res.waited_s = waited
    res.elapsed_s = round(elapsed, 1)
    if scope is None and used:
        res.scope = {"workers": used}
    return res


def _settle(  # noqa: PLR0913 -- the whole resolver tail, one keyword per facet
    cfg,
    repo,
    sha,
    base,
    cmd,
    *,
    command,
    ref,
    timeout_s,
    tick,
    changed_from,
    full,
    for_item,
    rates,
    extra_env=None,
    klass=None,
) -> Result:
    """Once ``sha`` and ``base`` are resolved: plan the scope, decide the host suite slot, merge
    the tree when the checks RUN -- under the slot for a full-suite run, so a base that moved
    while the run queued does not leave it stale (B-ci-merge-tree-stale-after-queue-wait) -- then
    run the checks and build the Result."""
    budget = timeout_s if timeout_s > 0 else cfg.ci.timeout_s
    holder = _holder(repo, ref)
    override = bool(command.strip())
    used: dict[str, dict] = {}
    # The suite-side watchdog handoff: every test stage gets the owner pid and the OVERALL
    # deadline (start + budget), so a pytest session ends when its run is gone or over even
    # where this process's own timeout could not reach it (DX-ci-suite-owner-watchdog).
    env_extra = {
        **_merged_range_env(repo, changed_from),
        **(extra_env or {}),
        **owner_env(CLOCK.monotonic() + budget),
    }

    def plan(tree):
        return _plan(
            cfg,
            repo,
            cmd,
            tree,
            sha,
            base,
            changed_from,
            full=full,
            override=override,
            for_item=for_item,
        )

    def merged(tree):
        if stale := _stale_pins(tree, cfg, base, custom=override, repo=repo):
            return Result("failed", command=cmd, sha=sha, reason=stale)
        return plan(tree)

    def without_slot(tree, cmd, scope):
        if stale := _stale_pins(tree, cfg, base, custom=override, repo=repo):
            return Result("failed", command=cmd, sha=sha, reason=stale)
        p, out_prefix, waited, elapsed = _run_locked(
            cfg,
            holder,
            tree,
            cmd,
            scope,
            budget,
            tick,
            used,
            False,
            env_extra,
            klass=klass,
        )
        return _settled_result(p, elapsed, out_prefix, waited, cmd, scope, sha, base, used)

    def scoped_run(tree):
        # A selected run plans the scope now: run without the slot if it fits, else return None so
        # the caller merges afresh INSIDE the slot for the full-suite run.
        nonlocal cmd
        cmd, scope = plan(tree)
        return None if _needs_suite_slot(cfg, cmd, scope, rates) else without_slot(tree, cmd, scope)

    def override_run(tree):
        # A named command merges once and takes no slot; it never falls through to the slot path.
        name, scope = plan(tree)
        return without_slot(tree, name, scope)

    def terse_run(tree):
        return without_slot(tree, *plan(tree))

    # Only a selected run merges a tree to plan its scope before it knows whether it slots; a
    # full-suite run has no scope to plan and merges afresh INSIDE the slot, so its conflict (if
    # any) is decided there, not before the wait; a named command merges once and takes no slot.
    if for_item and not override:
        if (settled := _merged_once(repo, cfg, sha, base, cmd, scoped_run)) is not None:
            return settled
    elif override:
        return _merged_once(repo, cfg, sha, base, cmd, override_run)
    elif not _needs_suite_slot(cfg, cmd, None, rates):
        return _merged_once(repo, cfg, sha, base, cmd, terse_run)

    try:
        p, out_prefix, waited, cmd, scope, elapsed = _run_under_slot(
            cfg,
            holder,
            repo,
            sha,
            base,
            cmd,
            budget,
            tick,
            used,
            plan=merged,
            env_extra=env_extra,
            klass=klass,
            suite_scope="ci:selected" if for_item and not full else "ci:full",
        )
    except SL.SuiteBusy as busy:
        return _busy_result(cmd, sha, busy)
    if p is None:  # the fresh merge refused the run: a conflict, or stale pins
        out_prefix.waited_s = waited
        return out_prefix
    return _settled_result(p, elapsed, out_prefix, waited, cmd, scope, sha, base, used)


def _run_under_slot(  # noqa: PLR0913 -- the run's whole context, one parameter per facet
    cfg,
    holder,
    repo,
    sha,
    base,
    cmd,
    budget,
    tick,
    used,
    *,
    plan,
    env_extra=None,
    klass=None,
    suite_scope="ci:full",
):
    """A full-suite run: hold the host suite slot, merge ``sha`` with ``base`` INSIDE it (not
    before the queue wait, so a base that moved while the run queued cannot leave the tree stale:
    B-ci-merge-tree-stale-after-queue-wait), then run the checks in that fresh tree. ``plan(tree)``
    returns the tree's (scoped command, scope) or the Result that refuses it. Returns
    ``(run, out_prefix, waited, cmd, scope, elapsed)``: ``run`` is the process, or None with
    ``out_prefix`` the Result that refused the fresh merge and ``elapsed`` None (no command ran).
    The queue wait (`[ci].suite_wait_s`) is separate from ``budget``: the run keeps its whole
    budget however long it queued (B4f35548c0a)."""
    waited = None
    queued_at = CLOCK.monotonic()
    with SL.hold(cfg, holder, scope=suite_scope, klass=klass):
        waited = round(CLOCK.monotonic() - queued_at, 6)
        with merge_tree(repo, sha, base, lambda: pin_files(repo, cfg)) as (tree, failure):
            if tree is None:
                status = "failed" if getattr(failure, "kind", "") == CONFLICT else "unavailable"
                return (
                    None,
                    Result(status, command=cmd, sha=sha, reason=failure),
                    waited,
                    cmd,
                    None,
                    None,
                )
            planned = plan(tree)
            if isinstance(planned, Result):
                return None, planned, waited, cmd, None, None
            cmd, scope = planned
            p, out_prefix, elapsed = _execute(
                cfg, tree, cmd, scope, budget, tick, holding_suite=True, used=used,
                **_extra(env_extra),
            )  # fmt: skip
            return p, out_prefix, waited, cmd, scope, elapsed
    raise AssertionError("unreachable: SL.hold raises SuiteBusy instead of yielding past here")


def _run_locked(  # noqa: PLR0913, PLR0917 -- a suite slot already held: builder + facets
    cfg, holder, tree, cmd, scope, budget, tick, used, full_suite, env_extra=None, klass=None
):
    """`_execute`, holding a host suite slot when it runs the whole suite. Returns the process,
    its output prefix, the seconds spent queued for the slot (None without one), and the run's
    own elapsed seconds (B28537b615d). ``holder``
    is the suite-slot holder label (`_holder`); ``full_suite`` is read once at the caller --
    an empty named command is the suite, never `not cmd.strip()` on the materialized command.
    The queue wait (`[ci].suite_wait_s`) never comes off ``budget``: the timeout budgets the run
    alone (B4f35548c0a)."""
    waited: float | None = None
    queued_at = CLOCK.monotonic()
    with SL.hold(cfg, holder, scope="ci:full", klass=klass) if full_suite else nullcontext():
        if full_suite:  # the slot is held: everything before this was queueing
            waited = round(CLOCK.monotonic() - queued_at, 6)
        p, out_prefix, elapsed = _execute(
            cfg, tree, cmd, scope, budget, tick, holding_suite=full_suite, used=used,
            **_extra(env_extra),
        )  # fmt: skip
    return p, out_prefix, waited, elapsed


def _unfinished(p, cmd: str, sha: str, scope) -> Result | None:
    """The result of a run that never reached a verdict: it timed out, or its process did not
    start (the runner is missing, the slots are taken). None when the command ran."""
    if p.kind == TIMEOUT:
        return Result(
            "unavailable",
            command=cmd,
            sha=sha,
            reason=f"{p.reason}: raise [ci].timeout_s",
            scope=_scope_evidence(scope, sha),
        )
    if not p.ran:  # the runner is missing, the slots are taken, the process did not start
        return Result(
            "unavailable",
            command=cmd,
            sha=sha,
            reason=p.reason,
            scope=_scope_evidence(scope, sha),
        )
    return None


def _stale_pins(
    tree: Path, cfg: Config, base: str, *, custom: bool = False, repo: Path | None = None
) -> str:
    """Why the merge result's pinned outputs are stale, or "" (current, none, or not checkable).

    A read-only `pins regenerate --check` in the scratch tree, each recipe bounded by
    `[pins].after_merge_timeout_s`: one that cannot finish is unknown, and never fails the run.
    Not for a custom ``--command``, nor with `[ci].pins_precheck` off."""
    if custom or not cfg.ci.pins_precheck:
        return ""
    try:
        rep = regenerate_pins(tree, cfg, check=True, bounded=True)
    except Exception as exc:  # a precheck must not be what stops a run -- but it says so
        print(f"ci: the pins precheck could not run ({type(exc).__name__}: {exc})", file=sys.stderr)
        return ""
    if not rep.stale:  # a run-wide problem beside a stale pin does not hide it
        return ""
    if repo is not None:  # a pin stale on main, with an owner refreshing it, is not this item's
        note = precheck_note(repo, cfg, base=base, stale=[p.name for p in rep.stale])
        if note:
            return note
    names = ", ".join(p.name for p in rep.stale)
    return (
        f"pins stale after merging {base or 'the base'}: re-record them ({names}) with "
        "`ddflow pins regenerate`, commit, and run ci again"
    )


def _default_on_the_diff(
    repo: Path,
    cfg: Config,
    cmd: str,
    tree: Path,
    sha: str,
    base: str,
    changed_from: str,
    *,
    full: bool = False,
    override: bool = False,
) -> str:
    """``cmd`` scoped to the diff the check is about, when it is the default command. A
    whole-suite run -- ``--full``, or `[ci].tests_scope = "full"` on a run with no named
    ``--command`` -- keeps ``--all-files``; a command the operator wrote themselves (`[ci].command`,
    or a ``--command`` carrying the default phrase, with no merge range) runs as written. The
    after-merge check's resolved default (``changed_from`` names the range it added) is the one
    default that scopes: on the base itself there is no branch to compare with, so the commit just
    made is its first parent."""
    whole_suite = full or (not override and cfg.ci.tests_scope == "full")
    # This mirrors the `asked` below (`"selected" if not full and tests_scope == "selected" else
    # "full"`): both read "whole suite" as the SAME two cases only because `[ci].tests_scope` is a
    # binary {selected, full} choice. Keep them in step if the choice ever gains a third value.
    if (
        whole_suite
        or (override and not changed_from)
        or cfg.ci.command.strip()
        or DEFAULT_COMMAND not in cmd
    ):
        return cmd
    # (`merge` always says where its range began; this is for a caller that does not.)
    since = changed_from or (f"{sha}^" if W.rev(repo, base) == sha else base)
    return scope_to_diff(cmd, tree, since)


def _merged_range_env(repo: Path, changed_from: str) -> dict[str, str]:
    """The range a merge added as ``PRE_COMMIT_FROM_REF``/``PRE_COMMIT_TO_REF``, for the run's
    environment (never spliced into the command text, which may be any shell). An unscoped run
    (`--all-files`: a whole-suite or operator-written command) has pre-commit export no range,
    and a hook that scans commits (gitleaks-pushed.sh) would fall back to `origin/main..HEAD`,
    every unpushed local commit. A command already scoped (`--from-ref`) sets the same values
    itself. {} when no range is known."""
    since = W.rev(repo, changed_from) if changed_from else ""
    return {"PRE_COMMIT_FROM_REF": since, "PRE_COMMIT_TO_REF": "HEAD"} if since else {}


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


def _needs_suite_slot(cfg: Config, cmd: str, scope, rates: Sequence[float] = ()) -> bool:
    """Does this run queue for the host-wide full-suite slot? The whole suite does; a SELECTED
    run does when `admission.decide` says it is heavy, and the scope keeps why."""
    if _runs_whole_suite(cmd, scope):
        return True
    if scope is None or scope.scope != "selected":
        return False
    scope.admission = AD.decide(cfg, len(scope.tests), rates)
    return scope.admission["slot"]


def _runs_whole_suite(cmd: str, scope) -> bool:
    """The default pre-push command with its test hooks on, not narrowed to a selection."""
    if PRE_PUSH_RUN not in cmd or "SKIP=" in cmd:
        return False
    return scope is None or scope.scope != "selected"


def _holder(repo: Path, ref: str) -> str:
    return ENV.get("DDFLOW_AGENT") or f"{ref} of {repo} (pid {os.getpid()})"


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
            config.read_text(), cfg, source=source, cores=cores, holding_suite=holding_suite
        )
    if w is None:
        yield cmd
        return
    used["hooks"] = {"n": w.n, "replaces": "-n auto", **w.inputs}
    with fsio.temp_text(text, ".yaml") as name:
        yield cmd.replace("pre-commit run", f"pre-commit run -c {shlex.quote(str(name))}")


def _extra(env_extra) -> dict:
    """``env_extra`` as the keyword the executors take, absent when empty."""
    return {"env_extra": env_extra} if env_extra else {}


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
    # The operator's own [ci].command, run as they wrote it; on timeout its whole
    # process group dies, not just the shell (Bed0f5b6d99).
    p = CommandRunner().run(
        Declared(cmd, "[ci].command"),
        cwd=tree,
        env={
            **child_env(cfg, ci=True),
            **(env_extra or {}),
            **({"SKIP": scope.skip} if selected else {}),
            **DU.stage_env(),
        },
        timeout_s=budget,
        check_installed=False,  # checked before the scratch worktree was made
        on_tick=on_tick,
        tick_s=tick_s,
        suite_scope=(suite or SUITE_SCOPE.ScopePlan("off")).unit,
    )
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
        p = CommandRunner().run(
            Declared(cmd_, "the pre-commit `tests` hook"),
            cwd=tree,
            env={**child_env(cfg, ci=True), **(env_extra or {}), **DU.stage_env()},
            timeout_s=max(min(budget, 60), budget - int(spent)),  # what is left, 60 s at least
            check_installed=True,  # a missing runner is unavailable, not a failed test
            on_tick=on_tick,
            tick_s=tick_s,
            suite_scope=(suite or SUITE_SCOPE.ScopePlan("off")).unit,
        )
        spent += p.elapsed_s
        scope.ok[label] = p.ran and p.code == 0
        if not p.ran or _killed(p):  # killed by a signal: not a verdict (B512a5d7f35)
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


def _scope_evidence(scope, sha: str) -> dict:
    """The recorded scope with the stages that actually ran (``ran``: stage -> passed)."""
    if scope is None:
        return {}
    ev = scope.evidence(sha)
    if used := getattr(scope, "workers", None):
        ev["workers"] = used
    if admission := getattr(scope, "admission", None):
        ev["admission"] = admission
    if scope.scope == "selected":
        # stage -> True (passed) | False (ran and failed) | "unavailable" (never started)
        unran = getattr(scope, "unran", set())
        ev["ran"] = {k: ("unavailable" if k in unran else v) for k, v in scope.ok.items()}
    return ev


def _result(p, out_prefix: str, cmd: str, sha: str, base: str, scope) -> Result:
    out = out_prefix + p.output  # a shell "not found" exit is the command's verdict: it ran
    # A negative exit is a signal: the process was killed from outside before it could report
    # a verdict, so it is unavailable, never a failed check (B512a5d7f35). `p.code` is None only
    # for a run that timed out or never started, both of which `_unfinished` already turned away.
    # A killed run gives no verdict, so it records no hook checks either (a half-run 'Failed'
    # line is not a verdict).
    killed = _killed(p)
    checks = parse_checks(out) if not killed else []
    if out_prefix and not killed:  # the hooks passed and the selected tests ran after them
        for label, count in (("selected", len(scope.tests)), ("always", len(scope.always))):
            if label in scope.ok:
                name = f"{label} tests ({count} files)"
                checks.append(Check(name, scope.ok[label]))
    if p.code != 0 and not killed and not any(not c.ok for c in checks):
        checks.append(Check("command", False, f"exit {p.code}"))
    if not killed and p.code == 0 and _full_run_ran_no_test(cmd, scope, checks):
        return Result(
            "unavailable",
            checks=checks,
            sha=sha,
            merged_with=base,
            command=cmd,
            reason=(
                "the pre-commit `tests` hook was skipped (the diff matched no test file), so no "
                "test ran: running none passes vacuously, and the gate is unavailable, not passed"
            ),
            output_tail=out[-TAIL_CHARS:],
            output=out,
            scope=_scope_evidence(scope, sha),
        )
    return Result(
        "unavailable" if killed else "passed" if p.code == 0 else "failed",
        checks=checks,
        sha=sha,
        merged_with=base,
        command=cmd,
        reason=""
        if p.code == 0
        else (f"{cmd} killed by signal {-p.code}" if killed else f"{cmd} exited {p.code}"),
        output_tail=out[-TAIL_CHARS:],
        output=out,
        failures=failure_evidence(out) if p.code != 0 and not killed else {},
        scope=_scope_evidence(scope, sha),
    )


def _full_run_ran_no_test(cmd: str, scope, checks: list[Check]) -> bool:
    """Does a FULL-scope item run's pre-commit test hook report nothing? On an empty diff the
    file-filtered `tests` hook is skipped, so only non-test hooks (gitleaks, lint) run and
    `passed` would be vacuous: unavailable, never passed (B717b798547, r-unavailable-not-pass).
    A selected scope and a non-pre-commit command are untouched."""
    if scope is None or scope.scope != "full" or "pre-commit run" not in cmd:
        return False
    return not any("test" in c.id.lower() for c in checks)
