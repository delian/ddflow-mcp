"""Run the last failed tests first, and record how soon a run showed its first failure.

A rerun after a fix used to execute the whole selected set in default order, so a test that was
still broken reported at the end of a run that costs minutes (FF-failed-first). ddflow orders
from its OWN gate evidence (the item's last failed `ci` and `unit_tests` ids, and the tests of
the files its diff touches), not from pytest's cache: its runs happen in scratch worktrees with
a per-run cache directory and under xdist.

How it reaches the project's pytest: `session` writes the ids file and the plugin
(`ddflow/templates/pytest/ddflow_failed_first.py.txt`, standard library only, because it runs in
whatever interpreter the project's tests use) into a scratch directory, and returns the
environment that finds it (the directory, with a pytest11 entry point, on `PYTHONPATH`). The plugin orders in ``pytest_collection_modifyitems`` before xdist distributes,
identically in every worker, and appends its timestamps to a file that `read_outcome` reads. A
missing or unreadable ids file is the ordinary order, never an error.

What to run when only the whole suite would do (`choose`, B-hub-change-runs-no-related-test).
A change to a hub module or to test infrastructure reaches hundreds of test files, and the suite is
left to the scheduled run. The nearest files by import say little then. Replayed over the red mains on
record that had one known culprit, 14 of them after such a change, with the ordinary budget of 100
files beside the guards that every change runs, the nearest hold a failing file for 7 of them and
the files that failed most often before, whatever the change was, for 11; more files caught no more.
So: the tests the change touches and those that declare they govern it, then what failed before, with
every fifth place for a test file added lately, which had no time to fail. What is left of the budget
goes to the nearest.

An ordinary change (`beside`, CI-failed-before-for-ordinary-changes) keeps the tests it reaches and
takes the same order beside them, for `[ci].failed_before` files on top of the budget. Over 36 red mains with one known culprit
that runs a failing file for 27, the nearest alone for 20. A change that reaches more than the budget
keeps the nearest half (`[ci].failed_before_keep`): that pays for the rest, and lost none of the 20. One that reaches less keeps
them all, since a run that left a reached test out is no pass.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import chain, islice
from pathlib import Path
from typing import Any

from ...adapters import git as GIT
from ...adapters.env import DEFAULT as ENV
from ...adapters.env import PATH_SEP
from ...infra import fsio
from ..gates.failed_gate import file_of_test

#: The file naming the ids to run first (JSON: ``{"ids": [...], "files": [...]}``).
IDS_ENV = "DDFLOW_FAILED_FIRST_FILE"
#: The JSON-lines file the plugin appends its timestamps to.
OUT_ENV = "DDFLOW_FAILED_FIRST_OUT"
#: Set by the plugin to its pid: a pytest a test starts inside the run stands down.
ACTIVE_ENV = "DDFLOW_FAILED_FIRST_ACTIVE"
#: The module name of the plugin copy, loaded as a pytest11 entry point.
PLUGIN = "ddflow_failed_first"
PLUGIN_SOURCE = (
    Path(__file__).resolve().parent.parent.parent / "templates" / "pytest" / f"{PLUGIN}.py.txt"
)

#: Of this many places one goes to a test file added lately (`[ci].failed_before_new`).
SHARE = 5


@dataclass(frozen=True)
class Mix:
    """`[ci].failed_before`, `failed_before_new` and `failed_before_keep`."""

    places: int = 20
    new: int = SHARE
    keep: int = 50


@dataclass(frozen=True)
class Plan:
    """What to run first: failed test ids, then the test files the diff touches."""

    ids: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    #: the files of every failed test no run has judged since: a selected run takes them before any
    #: cut, whether or not the ordering is on (`ci_scope.plan`)
    owed: tuple[str, ...] = ()
    #: the test files that failed for an item before, best first (`failed_most`); asked
    #: only when a run has to choose by it
    before: Callable[[], list[str]] = list

    def __bool__(self) -> bool:
        return bool(self.ids or self.files)


@dataclass
class Session:
    """The environment a run needs (empty without a plan) and where it will find the outcome."""

    env: dict[str, str] = field(default_factory=dict)
    out: Path | None = None

    def outcome(self) -> dict[str, Any]:
        """What the plugin noted (see `read_outcome`); {} when there was no plan."""
        if not self.env or self.out is None:
            return {}
        return read_outcome(self.out)


def plan_of(
    ids: list[str],
    touched: Callable[[], list[str]],
    suites: Any,
    before: Callable[[], list[str]] = list,
) -> Plan:
    """The plan for a run that owes the failed tests ``ids``; ``suites`` is `[suites]`."""
    owed = tuple(dict.fromkeys(map(file_of_test, ids)))
    if not suites.failed_first:
        return Plan(owed=owed, before=before)
    return Plan(tuple(ids[: suites.failed_first_max_ids]), tuple(touched()), owed, before)


_PLAN: ContextVar[Plan] = ContextVar("ddflow_ci_plan", default=Plan())  # noqa: B039 -- frozen


def owed_files() -> tuple[str, ...]:
    """`Plan.owed` of the run this is planned in, () outside one."""
    return _PLAN.get().owed


def failed_before() -> list[str]:
    """`Plan.before` of the run this is planned in, [] outside one."""
    return _PLAN.get().before()


@contextmanager
def session(plan: Plan, parent_env: Mapping[str, str] | None = None) -> Iterator[Session]:
    """One run under ``plan``: its ordering (`_ordering`) and what it owes (`owed_files`)."""
    token = _PLAN.set(plan)
    try:
        with _ordering(plan, parent_env) as got:
            yield got
    finally:
        _PLAN.reset(token)


@contextmanager
def _ordering(plan: Plan, parent_env: Mapping[str, str] | None) -> Iterator[Session]:
    """Write the ids file and the plugin into a scratch directory for one run, yield the
    environment that finds them (``parent_env``'s own PYTHONPATH kept), and
    remove the directory after. No plan: an empty session, nothing written."""
    if not plan:
        yield Session()
        return
    base = dict(ENV.snapshot() if parent_env is None else parent_env)
    with fsio.scratch_dir("ddflow-failed-first-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        fsio.atomic_write(root / f"{PLUGIN}.py", PLUGIN_SOURCE.read_text(encoding="utf-8"))
        ids_file = root / "ids.json"
        fsio.atomic_write(ids_file, json.dumps({"ids": list(plan.ids), "files": list(plan.files)}))
        out = root / "out.jsonl"
        # Loaded as a pytest11 entry point of a dist-info beside the module, not by `-p`: a pytest
        # whose environment lost PYTHONPATH (a test that builds its own) then simply does not
        # find the plugin, where `-p` would stop it with "Error importing plugin".
        info = root / f"{PLUGIN}-0.dist-info"
        info.mkdir()
        fsio.atomic_write(info / "METADATA", f"Metadata-Version: 2.1\nName: {PLUGIN}\nVersion: 0\n")
        fsio.atomic_write(info / "entry_points.txt", f"[pytest11]\n{PLUGIN} = {PLUGIN}\n")
        old_path = base.get("PYTHONPATH", "")
        env = {
            IDS_ENV: str(ids_file),
            OUT_ENV: str(out),
            ACTIVE_ENV: "",  # a run of its own: not nested in the one that started this process
            "PYTHONPATH": f"{root}{PATH_SEP}{old_path}" if old_path else str(root),
        }
        yield Session(env=env, out=out)


def read_outcome(out: Path) -> dict[str, Any]:
    """What the plugin noted. ``ran_failed_first`` is the ids it REALLY ordered first (those the
    collection held), never the plan: absent when no pytest session ordered anything, so a run
    the plugin never reached cannot claim it. ``first_failure_at_s`` is the seconds from the start
    of the run's first pytest session (collection included) to the earliest failed test after
    it, ``first_failure_id`` which test; absent without a failure. By timestamp, not line order."""
    got: dict[str, Any] = {}
    starts: list[float] = []
    fails: list[tuple[float, str]] = []
    ordered: list[str] = []
    try:
        lines = Path(out).read_text(encoding="utf-8").splitlines()
    except OSError:
        return got
    for line in lines:
        try:
            row = json.loads(line)
            ev = row["ev"]
            if ev == "ordered":
                ordered += [str(i) for i in row["ids"]]
            else:
                at = float(row["at"])
                if ev == "start":
                    starts.append(at)
                elif ev == "fail":
                    fails.append((at, str(row.get("id", ""))))
        except (ValueError, KeyError, TypeError):
            continue
    if ordered:
        got["ran_failed_first"] = list(dict.fromkeys(ordered))
    after = sorted(f for f in fails if starts and f[0] >= min(starts))
    if after:
        got["first_failure_at_s"] = round(after[0][0] - min(starts), 3)
        got["first_failure_id"] = after[0][1]
    return got


def failed_most(items: Iterable[Any]) -> list[str]:
    """The test files that failed in a gate of ``items``, those that did for the most items first
    and the latest failure breaking a tie. Once per item: a flaky test, or an item that ran its
    gates twenty times, does not fill the list."""
    by: dict[str, set[str]] = defaultdict(set)
    last: dict[str, str] = {}
    for it in items:
        for run in it.gate_history:
            ids = run.evidence.get("failed_tests") if isinstance(run.evidence, dict) else None
            for test in ids if isinstance(ids, (list, tuple)) else ():
                file = file_of_test(str(test))
                by[file].add(it.id)
                last[file] = max(last.get(file, ""), run.at or "")
    names = sorted(by)
    names.sort(key=lambda f: last[f], reverse=True)
    return sorted(names, key=lambda f: -len(by[f]))


def added_lately(tree: Path, most: int) -> list[str]:
    """The paths the last ``most`` commits that added a file under a test directory added, newest
    first; [] when git cannot say. The caller keeps the test files."""
    log = GIT.run(
        tree, "log", "--no-merges", "--diff-filter=A", "--name-only", "--format=", "-n", str(most),
        "--", ":(glob)**/test*/**",
    )  # fmt: skip
    return list(dict.fromkeys(filter(None, log.out.splitlines()))) if log.ok else []


def _shared_out(first: Iterable[str], second: Iterable[str], share: int) -> Iterator[str]:
    """``first``, with every ``share``-th place given to ``second`` (0: none)."""
    a, b = iter(first), iter(second)
    while share:
        part = [x for _, x in zip(range(share - 1), a, strict=False)]
        extra = next(b, None)
        if not part and extra is None:
            return
        yield from part
        if extra is not None:
            yield extra
    yield from a


def _is_top(test: Any) -> bool:
    """A test the change touches, or one that declares it governs the change: never left out."""
    return test.reason == "changed" or test.reason.startswith("governs ")


def _often(
    free: Collection[str], failed: Iterable[str], added: Iterable[str], share: int, *,
    fill: bool = True,
) -> Iterator[str]:  # fmt: skip
    """What failed before and what was added lately, of the files ``free`` to be chosen. The others
    go before the places are given out: they would use them up. ``fill``: new files go on when no
    failed one is left; without it there is one for every ``share`` - 1 that failed."""
    old = [t for t in failed if t in free]
    new = [t for t in added if t in free and t not in old]
    if not fill:
        new = new[: len(old) // max(1, share - 1)]
    return _shared_out(old, new, share)


def beside(
    sel: Any, failed: Collection[str], added: Collection[str], most: int, mix: Mix,
    runs_anyway: Collection[str], over: bool,
) -> tuple[list[str], list[str]]:  # fmt: skip
    """(the reached tests to run, the tests to run beside them) for an ordinary change of which
    ``sel`` (a `Selection`) holds what it reaches within the budget ``most`` and, when it is
    ``over`` it, what is past it: see the module, "An ordinary change". Nothing is added for a change of layout and comments. No reached test is
    given up while the history is too short to fill the places."""
    paths = [t.path for t in sel.tests]
    places = 0 if sel.neutral else mix.places

    def taken(kept: list[str]) -> list[str]:
        free = set(sel.known).difference(kept, runs_anyway)
        return list(islice(_often(free, failed, added, mix.new, fill=False), places))

    if over and places:
        near = sel.near[: (most * mix.keep + 99) // 100]
        half = {*near, *(t.path for t in sel.tests if _is_top(t))}
        kept = [t for t in paths if t in half]
        often = taken(kept)
        if len(often) == places:
            return kept, often
    return paths, taken(paths)


def choose(
    sel: Any, failed: Iterable[str], added: Iterable[str], most: int, runs_anyway: Collection[str],
    share: int = SHARE,
) -> list[str]:  # fmt: skip
    """At most ``most`` test files (0: no bound) for a change of which ``sel`` (a `Selection`) says
    what it reaches: see the module, "What to run". ``failed`` and ``added`` may name files that are no test of
    this tree; ``runs_anyway`` is what the guards take. A changed or declared one is never cut."""
    top = [t.path for t in sel.tests if _is_top(t)]
    out = [t for t in dict.fromkeys(top) if t not in runs_anyway]
    free = set(sel.known).difference(out, runs_anyway)
    near = sorted((*sel.tests, *sel.cut), key=lambda t: t.rank)
    rest = dict.fromkeys(
        chain(_often(free, failed, added, share), (t.path for t in near if t.path in free))
    )
    return [*out, *islice(rest, max(0, most - len(out)) if most else None)]
