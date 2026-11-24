"""Compile the declarative condition, evaluate a condition three-valued, and render it (SJ-when-grammar).

The second half of `core.jobwhen` (split for size): the parser and the types are there, the declarative
table's compiler, the evaluator and the canonical text are here. PURE; see `core.jobwhen` for the language.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from . import clock
from .jobwhen import (
    BOOL,
    DAY_S,
    DECLARATIVE_OPS,
    DURATION,
    FLOAT,
    INT,
    LIST,
    MAX_DEPTH,
    MAX_LIST,
    MAX_STRING,
    STR,
    TIMESTAMP,
    UNIT_S,
    Catalog,
    Node,
    Tok,
    WhenError,
    _Builder,
    _nearest,
)


def _scalar_node(b: _Builder, v: Any, where: str) -> Node:
    if isinstance(v, bool):
        return b.node("lit", BOOL, 0, value=v)
    if isinstance(v, int):
        return b.node("lit", INT, 0, value=v)
    if isinstance(v, float):
        return b.node("lit", FLOAT, 0, value=v)
    if isinstance(v, str) and len(v) <= MAX_STRING:
        return b.node("lit", STR, 0, value=v)
    raise WhenError(
        "a value is a bool, a number or a string of at most 256 characters", where=where
    )


def _leaf(b: _Builder, t: Mapping[str, Any], where: str) -> Node:
    name, op, value = t.get("fact"), t.get("op"), t.get("value")
    if not isinstance(name, str) or name not in b.catalog:
        raise WhenError(f"no fact {name!r}{_nearest(str(name), b.catalog)}", where=f"{where}.fact")
    if op not in DECLARATIVE_OPS:
        raise WhenError(
            f"op is one of {', '.join(DECLARATIVE_OPS)}, got {op!r}", where=f"{where}.op"
        )
    ref = b.node("fact", b.catalog[name].type, 0, value=name)
    here = Tok("op", op, -1)
    try:
        if op == "in":
            if not isinstance(value, list) or not 0 < len(value) <= MAX_LIST:
                raise WhenError(
                    f"'in' takes a list of 1 to {MAX_LIST} values", where=f"{where}.value"
                )
            items = [_scalar_node(b, v, f"{where}.value") for v in value]
            return b.membership("in", here, ref, b.node("list", LIST, 0, kids=items))
        rhs = _scalar_node(b, value, f"{where}.value")
        b.check_compare(op, here, ref, rhs)
        return b.node("cmp", BOOL, 0, value=op, kids=(ref, rhs))
    except WhenError as exc:
        if exc.where:  # already says exactly where
            raise
        raise WhenError(exc.message, where=where) from None


def _table(b: _Builder, t: Any, where: str, depth: int) -> Node:
    if depth > MAX_DEPTH or not isinstance(t, Mapping):
        raise WhenError(f"a when node is a table at most {MAX_DEPTH} deep", where=where)
    if "fact" in t:
        return _leaf(b, t, where)
    shape = [k for k in ("all", "any", "not") if k in t]
    if len(shape) != 1 or len(t) != 1:
        raise WhenError(
            "a when node has exactly one of all, any, not (or fact, op and value)", where=where
        )
    key = shape[0]
    if key == "not":
        inner = _table(b, t["not"], f"{where}.not", depth + 1)
        if inner.type != BOOL:
            raise WhenError("not needs a true/false node", where=where)
        return b.node("not", BOOL, 0, kids=(inner,))
    kids = t[key]
    if not isinstance(kids, list) or not 0 < len(kids) <= MAX_LIST:
        raise WhenError(f"{key} is a list of 1 to {MAX_LIST} nodes", where=f"{where}.{key}")
    built = [_table(b, k, f"{where}.{key}[{n}]", depth + 1) for n, k in enumerate(kids)]
    return b.join("and" if key == "all" else "or", built, -1)


def from_declarative(table: Mapping[str, Any], catalog: Catalog) -> Node:
    """The AST of the declarative `all` / `any` / `not` / `{fact, op, value}` table: the SAME nodes the
    text form gives. Raises `WhenError` (with the path of the bad node), nothing else."""
    if not isinstance(table, Mapping) or not table:
        raise WhenError("the declarative condition is a non-empty table", where="when")
    return _table(_Builder(catalog), table, "when", 1)


# -- evaluation (three-valued) --------------------------------------------------------------------


@dataclass(frozen=True)
class Unknown:
    """No value: the reason. Everything that needs it is unknown too."""

    reason: str


#: A fact source: ``(name, arguments) -> (available, value, reason)``.
FactSource = Callable[[str, dict[str, Any]], tuple[bool, Any, str]]


@dataclass(frozen=True)
class Truth:
    """``value`` is True, False, or None for UNAVAILABLE; ``facts`` the fact names actually read."""

    value: bool | None
    reason: str = ""
    facts: tuple[str, ...] = ()


def _first_unknown(vals: Iterable[Any]) -> Unknown | None:
    return next((v for v in vals if isinstance(v, Unknown)), None)


class _Eval:
    def __init__(self, source: FactSource, now: float) -> None:
        self.source, self.now, self.used = source, now, []

    def run(self, n: Node) -> Any:
        return getattr(self, f"k_{n.kind}")(n)

    def k_lit(self, n: Node) -> Any:
        return n.value

    def k_list(self, n: Node) -> list[Any]:
        return [self.run(k) for k in n.kids]

    def k_fact(self, n: Node) -> Any:
        if n.value not in self.used:
            self.used.append(n.value)
        ok, value, reason = self.source(n.value, dict(n.named))
        return value if ok else Unknown(f"fact {n.value} is unavailable: {reason}")

    def k_not(self, n: Node) -> Any:
        v = self.run(n.kids[0])
        return v if isinstance(v, Unknown) else not v

    def k_neg(self, n: Node) -> Any:
        v = self.run(n.kids[0])
        return v if isinstance(v, Unknown) else -v

    def k_nary(self, n: Node) -> Any:
        decisive = n.value == "or"  # `or` is decided by a true, `and` by a false
        unknown: Unknown | None = None
        for kid in n.kids:
            v = self.run(kid)
            if isinstance(v, Unknown):
                unknown = unknown or v
            elif v is decisive:
                return decisive
        return unknown if unknown is not None else not decisive

    def k_cmp(self, n: Node) -> Any:
        a, b = (self.run(k) for k in n.kids)
        if u := _first_unknown((a, b)):
            return u
        return {
            "==": a == b,
            "!=": a != b,
            "<": a < b,
            "<=": a <= b,
            ">": a > b,
            ">=": a >= b,
        }[n.value]

    def k_in(self, n: Node) -> Any:
        left, items = self.run(n.kids[0]), self.run(n.kids[1])
        if isinstance(left, Unknown):
            return left
        found = any(not isinstance(i, Unknown) and i == left for i in items)
        unknown = _first_unknown(items)
        result: Any = True if found else (unknown if unknown is not None else False)
        return result if isinstance(result, Unknown) or n.value == "in" else not result

    def k_arith(self, n: Node) -> Any:
        a, b = (self.run(k) for k in n.kids)
        if u := _first_unknown((a, b)):
            return u
        return self.arith(n.value, a, b)

    @staticmethod
    def arith(op: str, a: Any, b: Any) -> Any:
        if op == "/":
            return Unknown("division by zero") if b == 0 else a / b
        return {"+": a + b, "-": a - b, "*": a * b}[op]

    def k_call(self, n: Node) -> Any:
        f = n.value
        if f in ("any", "all"):
            return self.kleene(f, self.run(n.kids[0]))
        args = [self.run(k) for k in n.kids]
        if u := _first_unknown(args):
            return u
        table: dict[str, Callable[..., Any]] = {
            "min": lambda *a: min(a),
            "max": lambda *a: max(a),
            "abs": abs,
            "len": len,
            "contains": lambda s, x: x in s,
            "startswith": lambda s, p: s.startswith(p),
            "endswith": lambda s, p: s.endswith(p),
            "days_since": lambda t: (self.now - t) / DAY_S,
        }
        if f == "ratio":
            return self.arith("/", args[0], args[1])
        if f == "contains" and isinstance(args[0], list):
            return any(not isinstance(i, Unknown) and i == args[1] for i in args[0])
        return table[f](*args)

    @staticmethod
    def kleene(word: str, items: list[Any]) -> Any:
        decisive = word == "any"
        unknown = None
        for v in items:
            if isinstance(v, Unknown):
                unknown = unknown or v
            elif v is decisive:
                return decisive
        return unknown if unknown is not None else not decisive


def evaluate(root: Node, source: FactSource, now: float) -> Truth:
    """True, False or UNAVAILABLE for a parsed condition. ``now`` is the Clock port's reading (for
    `days_since`); ``source`` answers a fact. Never raises for a well-formed AST: a fact source that
    misbehaves is the caller's bug, but an unavailable fact is an answer, not an error."""
    ev = _Eval(source, now)
    got = ev.run(root)
    used = tuple(ev.used)
    if isinstance(got, Unknown):
        return Truth(None, got.reason, used)
    return Truth(bool(got), "", used)


# -- the canonical text (what a write echoes) -----------------------------------------------------

_PREC = {
    "or": 10,
    "and": 20,
    "not": 30,
    "cmp": 40,
    "in": 40,
    "+": 50,
    "-": 50,
    "*": 60,
    "/": 60,
    "neg": 70,
}


def _lit_text(v: Any, type_: str) -> str:
    if type_ == BOOL:
        return "true" if v else "false"
    if type_ == STR:
        body = v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
        return f'"{body}"'
    if type_ == DURATION:
        left, parts = int(v), []
        for unit, size in sorted(UNIT_S.items(), key=lambda kv: -kv[1]):
            if left >= size:
                parts.append(f"{left // size}{unit}")
                left %= size
        return "".join(parts) or "0s"
    if type_ == TIMESTAMP:
        return "@" + clock.iso_at(v, timespec="seconds")
    return repr(v)


def _value_text(v: Any) -> str:
    if isinstance(v, bool):
        return _lit_text(v, BOOL)
    if isinstance(v, str):
        return _lit_text(v, STR)
    if isinstance(v, list):
        return "[" + ", ".join(_value_text(x) for x in v) + "]"
    return repr(v)


def _prec(n: Node) -> int:
    if n.kind == "nary":
        return _PREC[n.value]
    if n.kind in ("arith",):
        return _PREC[n.value]
    return {"not": 30, "cmp": 40, "in": 40, "neg": 70}.get(n.kind, 100)


def render(n: Node) -> str:
    """The canonical text of an AST: parse(render(x)) is x, and the declarative form of a condition
    renders like its text form."""

    def side(k: Node, floor: int) -> str:
        text = render(k)
        return f"({text})" if _prec(k) < floor else text

    if n.kind == "lit":
        return _lit_text(n.value, n.type)
    if n.kind == "list":
        return "[" + ", ".join(render(k) for k in n.kids) + "]"
    if n.kind == "fact":
        args = ", ".join(f"{k}={_value_text(v)}" for k, v in n.named)
        return f"facts.{n.value}" + (f"({args})" if n.named else "")
    if n.kind == "not":
        return "not " + side(n.kids[0], 31)
    if n.kind == "neg":
        return "-" + side(n.kids[0], 71)
    if n.kind == "nary":
        floor = _PREC[n.value] + 1
        return f" {n.value} ".join(side(k, floor) for k in n.kids)
    if n.kind == "call":
        return f"{n.value}(" + ", ".join(render(k) for k in n.kids) + ")"
    if n.kind in ("cmp", "in"):
        a, b = n.kids
        return f"{side(a, 41)} {n.value} {side(b, 41)}"
    left, right = n.kids  # arith: left associative
    return f"{side(left, _PREC[n.value])} {n.value} {side(right, _PREC[n.value] + 1)}"


def fact_names(n: Node) -> tuple[str, ...]:
    """The facts a condition may read, in order of first use."""
    seen: list[str] = []

    def walk(x: Node) -> None:
        if x.kind == "fact" and x.value not in seen:
            seen.append(x.value)
        for k in x.kids:
            walk(k)

    walk(n)
    return tuple(seen)
