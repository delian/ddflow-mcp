"""One tick of the deferred whole-suite run: decide, run once, settle, report.

`tick` is what brief, session start, merge and complete call (D-deferred-full-suite-2026-12-01):
it asks `services.deferred.due`, runs the suite once for every covered request through the
`TestRunner` port, settles the store, and hands the outcomes to two sinks the caller supplies
(`record(item, state, verdict)` for each covered item's real outcome, `file_bug(plan)` for each
failing test file). Both sinks, the idle test, the run and the member search are parameters: the
tick holds no process, clock or event-log code, and a test drives it with fakes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...adapters.fsio import LockTimeout
from .. import deferred as D
from .. import testrunner as TRN
from ..gates.defs import load_gates


@dataclass(frozen=True)
class Tick:
    """What one tick did: ``ran`` False means it only decided (``why``)."""

    ran: bool
    why: str
    verdict: D.Verdict | None = None
    covered: tuple[str, ...] = ()
    bugs: tuple[D.BugPlan, ...] = field(default=())


def tick(  # noqa: PLR0913 -- the ports of one tick, all keyword-only
    *,
    now: float,
    store: D.Store,
    interval_s: float,
    max_wait_s: float,
    idle: bool,
    command: str,
    env: Mapping[str, str],
    runner: Any,
    is_ancestor: Callable[[str], bool],
    execute: D.Execute,
    search: D.Search,
    record: Callable[[str, str, D.Verdict], None],
    file_bug: Callable[[D.BugPlan], None],
    bug_cap: int = D.DEFAULT_BUG_CAP,
    force: bool = False,
) -> Tick:
    """Run the deferred suite when it is due (or ``force``), once, for every covered merge."""
    pending = store.requests()
    go, why = D.due(
        now=now,
        requests=pending,
        last_start=store.last_start(),
        interval_s=interval_s,
        max_wait_s=max_wait_s,
        idle=idle,
        last_unavailable=store.last_unavailable(),
    )
    if not go and not (force and pending):
        return Tick(False, why)
    reqs = D.covered(pending, is_ancestor)
    if not reqs:
        return Tick(False, "no pending merge is in the history of the tested head")
    verdict = D.run_full(
        command=command, env=env, requests=reqs, runner=runner, execute=execute, search=search
    )
    if verdict.state != D.UNAVAILABLE:
        store.note_start(now)  # an unavailable run counts for the retry backoff, not the interval
    plans: list[D.BugPlan] = []
    if verdict.state == D.UNAVAILABLE:
        store.note_unavailable(now)  # the requests stay pending
    else:
        for item, state in verdict.items.items():
            record(item, state, verdict)
        settled = [i for i, s in verdict.items.items() if s in (D.PASSED, D.FAILED)]
        store.settle(settled)
    if verdict.state == D.FAILED and runner is not None:
        suspects = verdict.culprits or verdict.suspects
        plans = D.bug_plans(verdict.failing, runner, suspects=suspects, cap=bug_cap)
        for plan in plans:
            file_bug(plan)
    return Tick(True, verdict.why or why, verdict, tuple(r.item for r in reqs), tuple(plans))


def awaiting_line(requests: Sequence[D.Request], *, now: float, max_wait_s: float) -> str:
    """The status line main shows while a full run is pending (empty when none is)."""
    if not requests:
        return ""
    if max_wait_s <= 0:
        return f"unknown, full run pending ({len(requests)} merge(s), no deadline)"
    left = max(0, int(min(r.at for r in requests) + max_wait_s - now))
    return f"unknown, full run pending ({len(requests)} merge(s), due within {left} s)"


def store_for(repo: Path) -> D.Store:
    """The deferred-run store of the repository (local state, never committed)."""
    return D.Store(Path(repo) / ".ddflow" / "local" / "deferred.json")


def request_after_merge(repo: Path, cfg: Any, item: str, sha: str, now: float) -> bool:
    """Leave a request for the scheduled whole-suite run after ``item`` landed as ``sha``: when
    the deferral is on and a `[test_runner]` adapter reads the project's unit_tests command (a
    suite nothing can read is never run, so nothing awaits it). Never raises: it rides a merge."""
    try:
        if cfg.ci.full_suite_interval_s <= 0:
            return False
        gdef = load_gates(Path(repo), cfg).get("unit_tests")
        if gdef is None or not gdef.command or TRN.resolve(gdef.command, cfg, Path(repo)) is None:
            return False
        store_for(repo).add(D.Request(item, sha, now))
        return True
    except (OSError, ValueError, LookupError, TypeError, AttributeError, LockTimeout):
        # a request is a convenience; the merge is the act
        return False
