"""One tick of the deferred whole-suite run: decide, run once, settle, report.

`tick` is what the run started by a merge, a completion or a command does (D-deferred-full-suite-2026-12-01):
it asks `services.deferred.due`, runs the suite once for every covered request through the
`TestRunner` port, settles the store, and hands the outcomes to two sinks the caller supplies
(`record(item, state, verdict)` for each covered item's real outcome, which answers why it could not
be recorded or nothing, `file_bug(plan)` for each
failing test file). Both sinks, the idle test, the run and the member search are parameters: the
tick holds no process, clock or event-log code, and a test drives it with fakes.
"""

from __future__ import annotations

import json
import math
import shlex
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...adapters import fsio, proc
from ...adapters.entropy import DEFAULT as ENTROPY
from ...adapters.env import DEFAULT as ENV
from ...adapters.fsio import LockTimeout, atomic_write, file_lock
from ...config import Config
from .. import deferred as D
from .. import jobs
from .. import suitelock as SL
from .. import testrunner as TRN
from ..gates.deferred_outcome import awaits_red_proof_run, leaves_suite_to_run
from ..gates.defs import load_gates
from ..harnessreg import LEGACY_SESSION_ENV


@dataclass(frozen=True)
class Tick:
    """What one tick did: ``ran`` False means it only decided (``why``)."""

    ran: bool
    why: str
    verdict: D.Verdict | None = None
    covered: tuple[str, ...] = ()
    bugs: tuple[D.BugPlan, ...] = field(default=())
    #: Results that could not be recorded, each with why: those merges still await a run.
    not_recorded: tuple[str, ...] = ()


def due_now(
    store: D.Store,
    *,
    now: float,
    interval_s: float,
    max_wait_s: float,
    idle: bool,
    requests: Sequence[D.Request] | None = None,
    backoff_s: float = 0.0,
) -> tuple[bool, str]:
    """Whether the deferred run is due, and why: the scheduling state (requests, last start, last
    unavailable) read from the store once, for every caller. A run that ended and is not on record is
    taken up at once: it tests nothing again."""
    pending = store.requests() if requests is None else requests
    if pending and interval_s > 0 and store.finished():
        return True, "a whole-suite run has ended and its result is not recorded yet"
    return D.due(
        now=now,
        requests=pending,
        last_start=store.last_start(),
        interval_s=interval_s,
        max_wait_s=max_wait_s,
        idle=idle,
        last_unavailable=store.last_unavailable(),
        last_end=store.last_end(),
        backoff_s=backoff_s,
    )


def due_line(store: D.Store, cfg: Any, now: float) -> str:
    """For the listing: whether the run is due now, and why. It starts nothing."""
    if not store.requests():
        return "no merge awaits a full run"
    go, why = due_now(
        store,
        now=now,
        interval_s=cfg.ci.full_suite_interval_s,
        max_wait_s=cfg.ci.full_suite_max_wait_s,
        idle=suite_idle(cfg),
        backoff_s=cfg.ci.full_suite_backoff_s,
    )
    return f"{'due' if go else 'not due'}: {why}. `ddflow ci deferred --run` runs it now"


def _settle(
    store: D.Store,
    verdict: D.Verdict,
    record: Callable[[str, str, D.Verdict], str | None],
    now: float,
    clock: Callable[[], float] | None,
    reqs: Sequence[D.Request],
) -> tuple[D.Verdict, tuple[str, ...]]:
    """Note what the run did to the store: its start (unless unavailable: that counts for the retry
    backoff, not the interval), its end when some merge still awaits (no back to back rerun), and
    each decided merge of ``reqs`` recorded, then settled. The verdict, with a merge whose result
    could not be recorded back to awaiting, and why each could not: a request is dropped only once
    its result is on record (Be2e5635e6f)."""
    unavailable = verdict.state == D.UNAVAILABLE
    if not unavailable:
        store.note_start(now)
    decided = (D.PASSED, D.FAILED)
    refused: dict[str, str] = {}
    if not unavailable:
        for item, state in verdict.items.items():
            if why := record(item, state, verdict):
                refused[item] = f"{item}: its result could not be recorded: {why}"
    items = {i: D.AWAITING if i in refused else s for i, s in verdict.items.items()}
    verdict = replace(verdict, items=items)
    if any(state not in decided for state in items.values()):
        store.note_end(clock() if clock else now)
    if unavailable:
        store.note_unavailable(now)  # the requests stay pending
    else:
        store.settle([r for r in reqs if items.get(r.item) in decided])
    return verdict, tuple(refused.values())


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
    record: Callable[[str, str, D.Verdict], str | None],
    file_bug: Callable[[D.BugPlan], None],
    bug_cap: int = D.DEFAULT_BUG_CAP,
    force: bool = False,
    absorb: Callable[[Sequence[str], Sequence[str]], Sequence[str]] | None = None,
    backoff_s: float = 0.0,
    clock: Callable[[], float] | None = None,
    credit: Callable[[], None] | None = None,
    rerun: Callable[[list[str]], Any] | None = None,
    touched: Callable[[Sequence[str]], set[str]] | None = None,
    file_flaky: Callable[[Sequence[str]], None] | None = None,
) -> Tick:
    """Run the deferred suite when it is due (or ``force``), once, for every covered merge.

    ``absorb(failing, suspects)`` records a sighting on the open bug of each failing file that
    has one and returns the ids left to file (None: all of them). ``credit()`` runs after that, for
    a run that passed or failed: it credits the open bugs whose tests passed. ``backoff_s`` is the wait after a
    run that settled nothing for some merge (0: a quarter of the interval), counted from the run's
    end read from ``clock`` (default: ``now``). ``rerun`` and ``touched`` are `D.run_full`'s;
    ``file_flaky(ids)`` files the flaky tests of the run, whatever else it decided."""
    pending = store.requests()
    go, why = due_now(
        store, now=now, interval_s=interval_s, max_wait_s=max_wait_s, idle=idle, requests=pending,
        backoff_s=backoff_s,
    )  # fmt: skip
    if not go and not (force and pending):
        return Tick(False, why)
    reqs = D.covered(pending, is_ancestor)
    if not reqs:
        return Tick(False, "no pending merge is in the history of the tested head")
    verdict = D.run_full(
        command=command, env=env, requests=reqs, runner=runner, execute=execute, search=search,
        rerun=rerun, touched=touched,
    )  # fmt: skip
    ended = clock() if clock else now
    plans: list[D.BugPlan] = []
    with _told(store, verdict, ended):
        if verdict.flaky and file_flaky:
            with store.filing():
                file_flaky(verdict.flaky)
        if verdict.state == D.FAILED and runner is not None:
            suspects = verdict.culprits or verdict.suspects
            with store.filing():  # two runs at once must not both file a file's first bug
                failing = absorb(verdict.failing, suspects) if absorb else verdict.failing
                plans = D.bug_plans(failing, runner, suspects=suspects, cap=bug_cap)
                for plan in plans:
                    file_bug(plan)
                if credit:
                    credit()
        elif verdict.state == D.PASSED and credit:
            with store.filing():
                credit()
        # last: a run that dies before this line is taken up again, and tells nothing twice
        verdict, not_recorded = _settle(store, verdict, record, now, lambda: ended, reqs)
    said = "; ".join([verdict.why or why, *not_recorded])
    store.note_result(ended, _in_short(verdict))
    store.drop_finished()
    covered = tuple(dict.fromkeys(r.item for r in reqs))
    return Tick(True, said, verdict, covered, tuple(plans), not_recorded)


@contextmanager
def _told(store: D.Store, verdict: D.Verdict, at: float) -> Iterator[None]:
    """When the outcome cannot be written to the log (a newer ddflow has worked on it since the run
    began), main's status says so; the ended run is kept (`D.Store.finished`)."""
    try:
        yield
    except Exception as err:
        why = f"{type(err).__name__}: {err}"[:160]
        with suppress(OSError, LockTimeout):
            store.note_result(
                at, f"{_in_short(verdict)}; could not be recorded ({why}): the next run records it"
            )
        raise


def _in_short(verdict: D.Verdict) -> str:
    """How a run ended, in a few words for main's status line."""
    parts = [verdict.state]
    if verdict.failing:
        parts.append(f"{len(verdict.failing)} failing")
    if verdict.flaky:
        parts.append(f"{len(verdict.flaky)} flaky")
    return ", ".join(parts)


def awaiting_line(
    requests: Sequence[D.Request],
    *,
    now: float,
    max_wait_s: float,
    last: tuple[float, str] = (0.0, ""),
) -> str:
    """The status line main shows while a full run is pending (empty when none is); ``last`` is how
    the last run ended (`D.Store.last_result`)."""
    if not requests:
        return ""
    at, said = last
    past = f"; last run {max(0, int(now - at)) // 60} min ago: {said}" if said else ""
    if max_wait_s <= 0:
        return f"unknown, full run pending ({len(requests)} merge(s), no deadline{past})"
    left = max(0, int(min(r.at for r in requests) + max_wait_s - now))
    return f"unknown, full run pending ({len(requests)} merge(s), due within {left} s{past})"


def store_for(repo: Path) -> D.Store:
    """The deferred-run store of the repository (local state, never committed)."""
    return D.Store(Path(repo) / ".ddflow" / "local" / "deferred.json")


def _leave_request(repo: Path, cfg: Any, item: str, sha: str, now: float, awaiting: bool) -> bool:
    """Leave the request (True), or decide there is none to leave (False); a store that cannot be
    written raises."""
    if cfg.ci.full_suite_interval_s <= 0 or not awaiting:
        return False
    if suite_of(repo, cfg).runner is None:
        return False
    mark_home(repo)  # first: a request whose home is not known would be started by no merge
    store_for(repo).add(D.Request(item, sha, now))
    return True


#: The path of the checkout whose own merges left the requests here. A copy of it holds another path,
#: and a clone, whose store is rebuilt from the log's gates, none.
HOME = "deferred.home"


def mark_home(repo: Path) -> None:
    """Note that a merge of this very checkout awaits the run."""
    home, path = Path(repo) / ".ddflow" / "local" / HOME, str(Path(repo).resolve())
    if not own_checkout(repo):
        atomic_write(home, path)


def own_checkout(repo: Path) -> bool:
    """Whether a merge made in THIS checkout awaits, or awaited, the run: only there may an automatic
    tick start it (B-read-starts-whole-suite-via-tick)."""
    try:
        said = fsio.read_text(Path(repo) / ".ddflow" / "local" / HOME, encoding="utf-8")
    except (OSError, ValueError):
        return False
    return said == str(Path(repo).resolve())


@dataclass(frozen=True)
class Suite:
    """The project's unit_tests command and the `[test_runner]` adapter that reads it (None when
    nothing does: such a suite is never run, so nothing awaits it)."""

    command: str = ""
    env: Mapping[str, str] = field(default_factory=dict)
    runner: Any = None
    gate: Any = None  #: the unit_tests `GateDef` the command was read from


def suite_of(repo: Path, cfg: Any) -> Suite:
    """Read the unit_tests gate and resolve its runner, once for every caller."""
    gdef = load_gates(Path(repo), cfg).get("unit_tests")
    if gdef is None or not gdef.command:
        return Suite()
    return Suite(gdef.command, dict(gdef.env), TRN.resolve(gdef.command, cfg, Path(repo)), gdef)


def suite_idle(cfg: Any) -> bool:
    """Whether the suite slot has nothing running or queued: a run may start without waiting."""
    rows, queued = SL.running(cfg)
    return not rows and not queued


def request_after_merge(
    repo: Path,
    cfg: Any,
    item: str,
    sha: str,
    now: float,
    *,
    awaiting: bool = True,
    on_error: Callable[[Exception], None] | None = None,
) -> bool:
    """Leave a request for the scheduled whole-suite run after ``item`` landed as ``sha``: when
    the deferral is on, ``awaiting`` (the item's ci is a deferred partial, or its red-main proof
    left the whole suite to the run) and a `[test_runner]` adapter reads the project's unit_tests
    command (a suite nothing can read is never run, so nothing awaits it). Never raises: it
    rides a merge; ``on_error`` hears why a request could not be left (the caller says it)."""
    try:
        return _leave_request(repo, cfg, item, sha, now, awaiting)
    except (OSError, ValueError, LookupError, TypeError, AttributeError, LockTimeout) as err:
        # a request is a convenience; the merge is the act
        if on_error is not None:
            on_error(err)
        return False


#: The claim of the one deferred run alive on this checkout, and its output.
RUN_MARKER = "deferred.run"
RUN_LOG = "deferred.log"
#: Who the detached run is in the log: nobody's lane, so its temporary folder is its own too.
RUN_AGENT = "deferred-run"
#: What the run must not take from the lane that starts it: its name and its temporary folder
#: (B-deferred-env). `api.tmp_scope` then gives it the folder of `RUN_AGENT`.
_LANE_ENV = ("DDFLOW_AGENT", "DDFLOW_AGENT_FAMILY", *LEGACY_SESSION_ENV)
_LANE_ENV += ("TMPDIR", "TMP", "TEMP", "PYTEST_DEBUG_TEMPROOT")


def read_claim(path: Path) -> dict[str, Any] | None:
    """The claim marker's record (``pid``, ``host``, ``at``): {} when there is none, None when
    it exists but cannot be read (a transient error, damage): then nothing is known, and a tick
    must not take the claim over."""
    try:
        data = json.loads(fsio.read_text(path, encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _stale_marker(marker: Path, now: float, deadline_s: float) -> bool:
    """Whether an UNREADABLE marker is old enough (by its file time, since its own text cannot be
    trusted) that its claim would have expired: a damaged marker then does not lock the run out
    for good."""
    try:
        return abs(now - fsio.stat_mtime(marker)) >= deadline_s  # a time ahead of ours is as old
    except OSError:
        return False


def claim_live(claim: Mapping[str, Any], *, now: float, deadline_s: float) -> bool:
    """Whether a run claim still holds. It must name a sane time (a claim without one is not
    trusted). On THIS host a claim that recorded its process's start identity holds exactly while
    that process lives with that identity, however long it runs (a recycled pid has another start
    time); a claim without one, or of another host (whose process cannot be checked here), holds
    inside its deadline, and for a local one the pid must be alive as well."""
    at = claim.get("at")
    pid = claim.get("pid")
    if not isinstance(at, int | float) or isinstance(at, bool):
        return False
    try:
        if not math.isfinite(at):
            return False
    except OverflowError:  # an integer too large for a float is not a time
        return False
    if at > now + deadline_s:  # from the future
        return False
    if claim.get("host", jobs.host()) == jobs.host():
        if not (isinstance(pid, int) and not isinstance(pid, bool) and proc.alive(pid)):
            return False
        start = claim.get("start")
        if isinstance(start, str) and start:
            return proc.proc_start(pid) == start  # the same process, however long it has run
    return now - at < deadline_s


def budget_s(cfg: Any) -> int:
    """The seconds the detached run's gate may take: the claim's own deadline (`_deadline_s`:
    `[ci].timeout_s`, the longest a request waits when that is unlimited), so the run is never
    cut short of what the claim holds for it, nor held beyond. A whole suite is what it runs: the
    CI budget, not the unit_tests gate's default."""
    return int(_deadline_s(cfg))


def _deadline_s(cfg: Any) -> float:
    """How long a run may hold the claim: the CI command's own budget (`[ci].timeout_s`; when that
    is unlimited, the longest a request waits), so a run is never owed more than it was given."""
    budget = float(cfg.ci.timeout_s)
    return budget if budget > 0 else float(cfg.ci.full_suite_max_wait_s) or 86400.0


#: Held (an OS file lock) by a run made in a command's or server's own process for as long as it
#: runs: the claim names a process that may live on, the lock ends with the run in any case.
RUN_HELD = "deferred.run.held"


def _over(claim: Mapping[str, Any], marker: Path, mine: bool) -> bool:
    """Whether the run of ``claim`` ended and only its claim was left behind: nobody holds `RUN_HELD`
    any more, or the caller got it (``mine``)."""
    if mine or not claim.get("held"):
        return bool(claim.get("held"))
    try:
        with file_lock(marker.with_name(RUN_HELD), 0):
            return True
    except (OSError, LockTimeout):
        return False


def _running(marker: Path, cfg: Any, now: float, mine: bool = False) -> str:
    """Which run holds ``marker`` ("" for none). Asked with its lock held."""
    held = read_claim(marker)
    if held is None and not _stale_marker(marker, now, _deadline_s(cfg)):
        return "not started: the claim marker cannot be read"
    held = held or {}
    if claim_live(held, now=now, deadline_s=_deadline_s(cfg)) and not _over(held, marker, mine):
        return f"running (pid {held.get('pid')} on {held.get('host', 'this host')})"
    return ""


#: How the detached run knows the claim made for it: the marker holds the same word. The name it runs
#: under (`RUN_AGENT`) proves nothing, anyone may pass it.
CLAIM_ENV = "DDFLOW_DEFERRED_CLAIM"


def _claim_of(pid: int, now: float, **more: Any) -> str:
    row = {"pid": pid, "host": jobs.host(), "at": now, "start": proc.proc_start(pid)}
    return json.dumps({**row, **more})


def _take(marker: Path, lock: Path, wait_s: float, cfg: Any, now: float, mine: str) -> tuple:
    """``(why the claim is not ours, whether it was made for us)``."""
    token = ENV.get(CLAIM_ENV)
    with file_lock(lock, wait_s):
        held = read_claim(marker) or {}
        given = bool(token) and held.pop("token", "") == token
        other = "" if given else _running(marker, cfg, now, bool(json.loads(mine).get("held")))
        if not other:  # a word given is used up: what this run starts inherits it
            atomic_write(marker, json.dumps(held) if given else mine)
    return other, given


@contextmanager
def claimed(repo: Path, cfg: Any, *, now: float) -> Iterator[str]:
    """Hold the claim for a run made in this process; the text is why not ("" when it is held). The
    detached run was given its claim by `start_if_due` (`CLAIM_ENV`), which ends with its process. A
    claim that cannot be given back holds nobody up (`_over`), and the result stands."""
    marker = Path(repo) / ".ddflow" / "local" / RUN_MARKER
    lock, wait_s = marker.with_name(marker.name + ".lock"), float(cfg.ci.suite_queue_grace_s)
    if ENV.get(CLAIM_ENV):
        # its launcher holds the lock until the claim names it, and has announced it: 0 is no wait
        wait_s = max(wait_s, float(Config().ci.suite_queue_grace_s))
    mine = _claim_of(proc.current_pid(), now)
    with ExitStack() as running:
        try:
            with suppress(LockTimeout):  # another run holds it: its claim says which
                running.enter_context(file_lock(marker.with_name(RUN_HELD), 0))
                mine = _claim_of(proc.current_pid(), now, held=True)
            other, given = _take(marker, lock, wait_s, cfg, now, mine)
        except (OSError, LockTimeout) as err:
            other, given = f"not started: the claim could not be taken ({err})", False
        try:
            yield other
        finally:
            if not other and not given:
                with suppress(OSError, LockTimeout), file_lock(lock, wait_s):
                    if read_claim(marker) == json.loads(mine):
                        fsio.unlink(marker, missing_ok=True)


def start_if_due(
    repo: Path,
    cfg: Any,
    *,
    now: float,
    idle: bool,
    spawn: Callable[..., int] | None = None,
) -> str:
    """Start the deferred run detached when one is due and none is alive; what happened, in a
    line. Called from merge (and `ddflow ci deferred`): one run at a time per checkout, claimed by
    a marker holding the run's pid, so a second tick finds it and does nothing."""
    store = store_for(repo)
    go, why = due_now(
        store,
        now=now,
        interval_s=cfg.ci.full_suite_interval_s,
        max_wait_s=cfg.ci.full_suite_max_wait_s,
        idle=idle,
        backoff_s=cfg.ci.full_suite_backoff_s,
    )
    if not go:
        return f"not due: {why}"
    marker = Path(repo) / ".ddflow" / "local" / RUN_MARKER
    argv = [sys.executable, "-m", "ddflow", "--agent", RUN_AGENT, "ci", "deferred", "--run"]
    token = ENTROPY.uuid4()
    command = f"unset {' '.join(_LANE_ENV)}\n{CLAIM_ENV}={token} {shlex.join(argv)}"
    # One claim at a time: the check and the write happen under one lock, and the claim names the
    # claimant's own pid (alive) until the run's pid replaces it.
    with file_lock(marker.with_name(marker.name + ".lock"), float(cfg.ci.suite_queue_grace_s)):
        if other := _running(marker, cfg, now):
            return other
        atomic_write(
            marker, json.dumps({"pid": proc.current_pid(), "host": jobs.host(), "at": now})
        )
        try:
            pid = (spawn or jobs.launch)(command, Path(repo), marker.with_name(RUN_LOG))
        except (OSError, RuntimeError):
            fsio.unlink(marker, missing_ok=True)
            raise
        atomic_write(marker, _claim_of(pid, now, token=token))

    return f"started (pid {pid}): {why}"


def retry_overdue(
    repo: Path,
    cfg: Any,
    *,
    now: float,
    spawn: Callable[..., int] | None = None,
) -> str:
    """Start the retry of a deferred run that ended unavailable, once its backoff is over, when a
    request has waited past ``[ci].full_suite_max_wait_s``; "" when nothing is overdue. It rides
    the lazy tick outside the tick's own stage budget (an earlier stage that spends the budget
    must not starve the one run everything waits for). Bounded: the claim marker (one run per
    checkout), the unavailable backoff and the claim's own time (a run that died before it could
    note anything is not restarted inside the backoff either) all stand in front of a start. The
    run itself still takes the suite lock and the host-load admission like any other."""
    wait = float(cfg.ci.full_suite_max_wait_s)
    interval = float(cfg.ci.full_suite_interval_s)
    if wait <= 0 or interval <= 0:
        return ""
    reqs = store_for(repo).requests()
    if not reqs or now - min(r.at for r in reqs) < wait:
        return ""
    claim = read_claim(Path(repo) / ".ddflow" / "local" / RUN_MARKER) or {}
    at = claim.get("at")
    if isinstance(at, int | float) and 0 <= now - at < D.backoff_of(
        interval, cfg.ci.full_suite_backoff_s
    ):
        return ""  # the last start is inside the backoff: it ended (or is running) there
    return start_if_due(repo, cfg, now=now, idle=suite_idle(cfg), spawn=spawn)


def tick_after_merge(
    repo: Path,
    cfg: Any,
    item: str,
    sha: str,
    now: float,
    say: Callable[[str], None],
    spawn: Callable[..., int] | None = None,
    *,
    awaiting: bool = True,
) -> None:
    """After a merge: leave its request, and start the deferred run when one is due and the suite
    slot is idle. Never raises and never blocks: it rides a merge."""
    lost: list[Exception] = []
    if not request_after_merge(repo, cfg, item, sha, now, awaiting=awaiting, on_error=lost.append):
        if lost:  # said, never silent: the item's ci gate still holds it for a rebuild
            say(
                f"deferred whole-suite run: the request for {item} was NOT recorded ({lost[0]}); "
                "`ddflow ci deferred --run` rebuilds it from the item's awaiting ci gate, or "
                "from its deferred_run record when its ci did not run"
            )
        return
    try:
        say(
            "deferred whole-suite run: "
            + start_if_due(repo, cfg, now=now, idle=suite_idle(cfg), spawn=spawn)
        )
    except (
        OSError,
        RuntimeError,
        ValueError,
        LookupError,
        TypeError,
        AttributeError,
        LockTimeout,
    ) as err:
        say(f"deferred whole-suite run: not started ({err})")


def rebuild_from_gates(store: D.Store, items: Mapping[str, Any], *, now: float) -> int:
    """Re-add the requests of merged items whose ci or unit_tests gate is a deferred partial and that the store
    does not hold (a lost or damaged file); how many were added. The gates are the record, the
    store a cache of it."""
    wanted = [
        D.Request(item_id, it.merged_sha, now)
        for item_id, it in items.items()
        if getattr(it, "merged_sha", "") and (leaves_suite_to_run(it) or awaits_red_proof_run(it))
    ]
    return store.add_missing(wanted)  # one locked change: no request is added twice or lost


def rebuild_if_on(cfg: Any, store: D.Store, items: Mapping[str, Any], *, now: float) -> int:
    """`rebuild_from_gates` while the deferral is on, else nothing."""
    if cfg.ci.full_suite_interval_s <= 0:
        return 0
    return rebuild_from_gates(store, items, now=now)
