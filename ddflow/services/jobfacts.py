"""Derived project facts for job conditions (SJ-facts; D-schedule-semantics-2026-11-23).

A fact is a NAMED, TYPED, DERIVED value a scheduled job's condition may read: how many lines changed
since the job last ran, whether main is red, how many bugs are open under some globs, whether anybody has
worked for ten minutes. None is stored (r-derive-dont-store): each is computed from the log's folded state,
the Clock port's `now` and git, when asked, and cached for the evaluation (one tick, one dry run).

* **Unavailable is not false.** A fact that cannot be computed -- git failed, there is no baseline, the
  source is not installed, a cap was reached -- is `FactValue(available=False, reason=...)`. It is never
  `0`, `False` or `None` wearing a value's coat: a condition over an unavailable fact is itself unknown
  (r-unavailable-not-pass), which the condition language (SJ-when-grammar) decides how to treat.
* **Through ports.** Git is the `Git` port (`adapters.git`, its fake `FakeGit` runs real git in a throwaway
  repository), time is the Clock port's reading handed in as `now`, the log is the folded `State` and a lazy
  `events` reader, main's state is a callable. A test supplies fakes for each; nothing here reads a wall
  clock, an environment variable or a file.
* **Bounded.** Git calls per evaluation are capped by `[scheduler].facts_max_git_calls` and counted in
  `FactCtx.git_calls`; identical git questions are asked once. A cap reached is a named UNAVAILABLE.
* **Stable names and types.** `FACTS` is the registry the condition grammar reads: the name, the type
  (`int`, `float` or `bool`), the arguments and their defaults. Facts live in `jobfacts_*.py` modules found
  by convention (`Registry(package=, prefix=)`), so a new fact is a new file.

`dry_run_report` is what a pass shows BEFORE it changes state: every fact it would read, with the value or
the reason it is unavailable, and the git calls it cost.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..adapters import git as GIT
from ..adapters.registry import Registry
from ..config import Config
from ..core.model import Schedule, State
from ..core.schedule_fire import NONFATAL, raise_if_fatal

INT, FLOAT, BOOL = "int", "float", "bool"
TYPES = (INT, FLOAT, BOOL)
STATE, GITCOST = "state", "git"


@dataclass(frozen=True)
class FactValue:
    """One fact's answer: a value, or why there is none. ``available`` False means NO value."""

    value: Any = None
    available: bool = True
    reason: str = ""

    def data(self) -> dict[str, Any]:
        return (
            {"value": self.value, "available": True}
            if self.available
            else {"value": None, "available": False, "reason": self.reason}
        )


def unavailable(reason: str) -> FactValue:
    return FactValue(None, False, reason)


@dataclass(frozen=True)
class Arg:
    name: str
    type: str  # "str", "list" or "float"
    default: Any = None
    doc: str = ""


@dataclass(frozen=True)
class FactDef:
    name: str
    type: str  # one of TYPES
    doc: str
    compute: Callable[[FactCtx, dict[str, Any]], FactValue]
    args: tuple[Arg, ...] = ()
    cost: str = STATE  # STATE (the fold alone) or GITCOST (asks git)

    def defaults(self) -> dict[str, Any]:
        return {a.name: a.default for a in self.args}


#: The facts, by name. Discovered: every `services/jobfacts_<family>.py` registers its own on import.
FACTS: Registry[FactDef] = Registry(
    "job fact", key=lambda f: f.name, package="ddflow.services", prefix="jobfacts_"
)


@dataclass
class FactCtx:
    """What a fact may read. Everything outside the fold is injected, so a test passes fakes."""

    repo: Path
    cfg: Config
    st: State
    #: The Clock port's wall reading, taken once for the evaluation.
    now: float
    git: Any = GIT
    #: The log's events, read only when a fact needs them (`idle_for_minutes`).
    events: Callable[[], list[Any]] = lambda: []
    #: Main's state (`services.mainwatch.MainState`), read only when a fact needs it.
    main: Callable[[], Any] | None = None
    #: The job a per-job fact (`age_days`, `churn_lines since=last_run`) is asked about.
    job: Schedule | None = None
    git_calls: int = 0
    _cache: dict[str, FactValue] = field(default_factory=dict)
    _git_cache: dict[tuple[str, ...], Any] = field(default_factory=dict)
    _events: list[Any] | None = None

    def run_git(self, *args: str, input: str | None = None) -> Any | None:
        """One git call, counted and cached; None when the cap is reached or git could not run (the
        caller says which in its UNAVAILABLE). A failed call is cached too: it is not asked twice."""
        key = args if input is None else (*args, "\0", input)
        if key in self._git_cache:
            return self._git_cache[key]
        if self.git_calls >= int(self.cfg.scheduler.facts_max_git_calls):
            return None
        self.git_calls += 1
        kw: dict[str, Any] = {} if input is None else {"input": input}
        got = self.git.run(self.repo, *args, **kw)
        self._git_cache[key] = got if getattr(got, "ok", False) else None
        return self._git_cache[key]

    def git_capped(self) -> bool:
        return self.git_calls >= int(self.cfg.scheduler.facts_max_git_calls)

    def all_events(self) -> list[Any]:
        if self._events is None:
            self._events = list(self.events())
        return self._events


# -- evaluation -----------------------------------------------------------------------------------


def _key(name: str, args: Mapping[str, Any]) -> str:
    return name + json.dumps(dict(args), sort_keys=True, default=str)


def validate(name: str, args: Mapping[str, Any] | None = None) -> list[str]:
    """What is wrong with asking for fact ``name`` with ``args``, statically (the condition grammar's
    check): an unknown name, an unknown argument. Empty when it is a valid question."""
    if name not in FACTS:
        return [f"no fact {name!r} (known: {', '.join(FACTS)})"]
    allowed = {a.name for a in FACTS[name].args}
    return [f"fact {name} has no argument {k!r}" for k in sorted(set(args or {}) - allowed)]


def evaluate(ctx: FactCtx, name: str, args: Mapping[str, Any] | None = None) -> FactValue:
    """The value of ``name`` with ``args`` (defaults filled in), cached for this context. Never
    raises: an unknown name or argument, or a compute that fails, is UNAVAILABLE with the reason."""
    problems = validate(name, args)
    if problems:
        return unavailable("; ".join(problems))
    fact = FACTS[name]
    full = {**fact.defaults(), **dict(args or {})}
    key = _key(name, full)
    if key not in ctx._cache:
        try:
            got = fact.compute(ctx, full)
        except NONFATAL as exc:  # a fact that fails is a fact nobody knows
            raise_if_fatal(exc)
            got = unavailable(f"{type(exc).__name__}: {exc}")
        ctx._cache[key] = got
    return ctx._cache[key]


def snapshot(ctx: FactCtx, names: list[str] | None = None) -> dict[str, FactValue]:
    """Every fact (or the named ones) at its argument defaults, by name."""
    return {n: evaluate(ctx, n) for n in (names or list(FACTS))}


def dry_run_report(
    ctx: FactCtx, wanted: list[tuple[str, Mapping[str, Any]]] | None = None
) -> list[dict[str, Any]]:
    """The rows a pass shows BEFORE it changes anything: each fact it would read, its arguments, its
    type, its value or the reason it has none, and the git calls used so far. Reads only."""
    todo = wanted if wanted is not None else [(n, {}) for n in FACTS]
    rows = []
    for name, args in todo:
        got = evaluate(ctx, name, args)
        fact = FACTS[name] if name in FACTS else None
        rows.append(
            {
                "fact": name,
                "args": {**(fact.defaults() if fact else {}), **dict(args)},
                "type": fact.type if fact else "",
                **got.data(),
                "git_calls": ctx.git_calls,
            }
        )
    return rows
