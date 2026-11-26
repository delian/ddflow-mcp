"""Compile and decide a job's condition against the registered facts (SJ-when-grammar).

The pure language is `core.jobwhen` (parser, types, limits) and `core.jobwhen_run` (declarative form,
three-valued evaluation, canonical text). This module is the seam between it and the rest:

* `catalog()` -- the facts the grammar may name, with their types and argument types, read from
  `services.jobfacts.FACTS` (so a new fact is a new file, and the grammar learns it with no edit);
* `compile_when(source)` -- definition-time: text, the declarative table, or `{"expr": "..."}` (the stored
  form of an expression) to a `Compiled`, or a `WhenError` naming the column or the path;
* `decide(compiled, ctx)` -- evaluation: the facts come through `jobfacts.evaluate` (the Git port, the
  Clock port's `now`), so an unavailable fact is an UNAVAILABLE term, and the job's decision is `fire`,
  `skip` or `unavailable` -- a condition that cannot be decided NEVER fires.

Wired (SJ-when-wiring): `services.schedule_fields` injects `check` into `core.schedule_fields.check_when`
(definition-time refusal); `schedule preview when "..."`, `add`/`edit` echo `Compiled.echo()` and
`list`/`show` print `canonical_of`; `services.schedule_tick` calls `decide` before it claims an
occurrence -- `unavailable` is recorded skipped once per key and never fires.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..core import jobwhen as JW
from ..core import jobwhen_run as JR
from . import jobfacts as JF

FIRE, SKIP, UNAVAILABLE = "fire", "skip", "unavailable"
#: The stored form of an expression condition inside a job's `when` table.
EXPR_KEY = JW.EXPR_KEY


def catalog() -> dict[str, JW.FactSig]:
    """Every registered fact as the grammar sees it: its type and its arguments' types."""
    return {
        name: JW.FactSig(f.type, {a.name: a.type for a in f.args})
        for name, f in ((n, JF.FACTS[n]) for n in JF.FACTS)
    }


@dataclass(frozen=True)
class Compiled:
    ast: JW.Node
    canonical: str
    facts: tuple[str, ...]

    def echo(self) -> dict[str, Any]:
        """What a write shows back (`schedule preview`): the condition as it was understood."""
        return {
            "canonical": self.canonical,
            "facts": list(self.facts),
            "nodes": _count(self.ast),
            "depth": self.ast.depth,
        }


def _count(n: JW.Node) -> int:
    return 1 + sum(_count(k) for k in n.kids)


def compile_when(
    source: str | Mapping[str, Any], cat: Mapping[str, JW.FactSig] | None = None
) -> Compiled:
    """The compiled condition. Raises `JW.WhenError` (only) for anything that is not a valid one."""
    cat = catalog() if cat is None else cat
    if isinstance(source, str):
        ast = JW.parse(source, cat)
    elif isinstance(source, Mapping) and set(source) == {EXPR_KEY}:
        ast = JW.parse(source[EXPR_KEY], cat)
    elif isinstance(source, Mapping):
        ast = JR.from_declarative(source, cat)
    else:
        raise JW.WhenError(f"a condition is text or a table, not {type(source).__name__}")
    return Compiled(ast, JR.render(ast), JR.fact_names(ast))


def check(source: str | Mapping[str, Any]) -> list[str]:
    """The definition-time problems of a condition, as lines (empty when it is valid)."""
    try:
        compile_when(source)
    except JW.WhenError as exc:
        return [str(exc)]
    return []


def canonical_of(when: Mapping[str, Any] | None) -> tuple[str, str]:
    """A stored condition as (canonical text, problem): ("", "") when the job has none; for one that
    no longer compiles (a fact removed since it was written) the text as stored and the refusal,
    never a raise."""
    if not when:
        return "", ""
    try:
        return compile_when(when).canonical, ""
    except JW.WhenError as exc:
        return _as_stored(when), str(exc)


def _as_stored(when: Any) -> str:
    """A condition that does not compile, as it was stored: the text of `{expr}`, a bare text, or the
    table's repr -- whatever its shape, never a raise."""
    if isinstance(when, Mapping) and isinstance(when.get(EXPR_KEY), str):
        return when[EXPR_KEY]
    if isinstance(when, str):
        return when
    return repr(dict(when)) if isinstance(when, Mapping) else repr(when)


@dataclass(frozen=True)
class Decision:
    """``fire`` (true), ``skip`` (false) or ``unavailable`` (could not be decided: never fires)."""

    decision: str
    reason: str = ""
    facts: Mapping[str, dict[str, Any]] | None = None

    @property
    def fires(self) -> bool:
        return self.decision == FIRE


def decide(compiled: Compiled, ctx: JF.FactCtx) -> Decision:
    """Evaluate ``compiled`` over the facts of ``ctx``. A fact is asked for only if the logic needs it
    (`and`/`or` short-circuit), and each is cached by the context, so one decision costs the git calls
    its terms need and no more."""
    read: dict[str, dict[str, Any]] = {}

    def source(name: str, args: dict[str, Any]) -> tuple[bool, Any, str]:
        got = JF.evaluate(ctx, name, args)
        read[name] = got.data()
        return got.available, got.value, got.reason

    truth = JR.evaluate(compiled.ast, source, ctx.now)
    if truth.value is None:
        return Decision(UNAVAILABLE, truth.reason, read)
    return Decision(FIRE if truth.value else SKIP, "", read)
