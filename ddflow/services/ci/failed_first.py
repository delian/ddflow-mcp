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
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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


@dataclass(frozen=True)
class Plan:
    """What to run first: failed test ids, then the test files the diff touches."""

    ids: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    #: the files of every failed test no run has judged since: a selected run takes them before any
    #: cut, whether or not the ordering is on (`ci_scope.plan`)
    owed: tuple[str, ...] = ()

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


def plan_of(ids: list[str], touched: Callable[[], list[str]], suites: Any) -> Plan:
    """The plan for a run that owes the failed tests ``ids``; ``suites`` is `[suites]`."""
    owed = tuple(dict.fromkeys(map(file_of_test, ids)))
    if not suites.failed_first:
        return Plan(owed=owed)
    return Plan(tuple(ids[: suites.failed_first_max_ids]), tuple(touched()), owed)


_OWED: ContextVar[tuple[str, ...]] = ContextVar("ddflow_ci_owed", default=())


def owed_files() -> tuple[str, ...]:
    """`Plan.owed` of the run this is planned in, () outside one."""
    return _OWED.get()


@contextmanager
def session(plan: Plan, parent_env: Mapping[str, str] | None = None) -> Iterator[Session]:
    """One run under ``plan``: its ordering (`_ordering`) and what it owes (`owed_files`)."""
    token = _OWED.set(plan.owed)
    try:
        with _ordering(plan, parent_env) as got:
            yield got
    finally:
        _OWED.reset(token)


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
