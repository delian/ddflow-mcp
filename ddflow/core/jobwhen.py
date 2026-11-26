"""The job CONDITION language: a closed grammar, a typed AST, a three-valued evaluator (SJ-when-grammar).

PURE: text (or the declarative `all` / `any` / `not` table) in, an AST out; an AST and the values of its
facts in, ``true`` / ``false`` / ``unavailable`` out. No clock, no file, no `eval`, no `ast`, no regex over
user text. Facts come from a CATALOG the caller supplies (`FactSig`: name, type, argument types) and, at
evaluation, from a callable the caller supplies, so `core` never imports the services that compute them
(r-hexagonal-clean-architecture). Decision D-schedule-semantics-2026-11-23.

    when = facts.main_red == false && facts.churn_lines(since="last_run", globs=["src/**"]) >= 200
           && (facts.idle_for_minutes > 10m || facts.queue_idle)

* **Closed.** Literals (int, float, `true`/`false`, "str", durations `90s 15m 2h30m 1d 1w`, timestamps
  `@2026-12-01T09:00:00Z`, lists `[...]`), fact references `facts.NAME` with optional NAMED literal
  arguments, `== != < <= > >=`, `in`, `not in`, `and`/`&&`, `or`/`||`, `not`/`!`, `+ - * /`, unary `-`,
  parentheses, and a function ALLOW-LIST (`min max abs len contains startswith endswith any all
  days_since ratio`). Not Turing-complete: no loops, recursion, assignment, user functions, attribute or
  item access, imports. The only identifiers are those words; a name that starts with `_` is refused.
* **Limits with visible stops.** Source 512 characters, AST depth 16, 128 nodes, lists of 32, strings of
  256, names of 64. Every refusal is a `WhenError` naming the column and the reason (and the nearest known
  name when a fact, an argument or a function is misspelt).
* **Typed at definition time.** Types are `int float bool str duration timestamp list`; a fact's type comes
  from the catalog, an argument must be a literal of the declared type, and the whole condition must be
  `bool`. A type error is a refusal, never a runtime surprise.
* **Three-valued.** An UNAVAILABLE fact makes every term that needs it unavailable (`Unknown`), and Kleene
  logic does the rest: `false and unavailable` is false, `true or unavailable` is true, everything else that
  touches it is unavailable -- never silently false. `and`/`or` short-circuit, so a fact a decided term does
  not need is never asked for (a git call saved).
* **Declarative equals expression.** `from_declarative` compiles the `all` / `any` / `not` / `{fact, op,
  value}` table (`core.schedule_fields.check_when`) to the SAME AST, so the two forms render and evaluate
  alike. `render` is the canonical text a write echoes (`schedule preview`).
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from . import clock

#: The key of a condition stored as text inside a job's `when` table: `when = { expr = "..." }`.
EXPR_KEY = "expr"
MAX_SOURCE = 512
MAX_DEPTH = 16
MAX_NODES = 128
MAX_LIST = 32
MAX_STRING = 256
MAX_NAME = 64
MAX_ARGS = 8
MAX_DIGITS = 15
MAX_TIMESTAMP = 40
ASCII_MAX = 127
COMPARE_BP = 40
DAY_S = clock.AGE_UNITS["days"][0]

INT, FLOAT, BOOL, STR, DURATION, TIMESTAMP, LIST = (
    "int",
    "float",
    "bool",
    "str",
    "duration",
    "timestamp",
    "list",
)
NUMERIC = (INT, FLOAT, DURATION)
UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
KEYWORDS = ("and", "or", "not", "in", "true", "false", "facts")
COMPARE = ("==", "!=", "<", "<=", ">", ">=")
#: What a declarative leaf may say (`schedule_fields.WHEN_OPS`).
DECLARATIVE_OPS = ("<", "<=", "==", ">=", ">", "in")


class WhenError(ValueError):
    """The ONLY exception the parser and checker raise: what is wrong and where (a 0-based column, or -1
    with a path for the declarative form)."""

    def __init__(self, message: str, pos: int = -1, where: str = "") -> None:
        self.message, self.pos, self.where = message, pos, where
        place = f"column {pos + 1}: " if pos >= 0 else (f"{where}: " if where else "")
        super().__init__(f"{place}{message}")


def _nearest(word: str, known: Iterable[str]) -> str:
    near = difflib.get_close_matches(word, list(known), n=1, cutoff=0.6)
    return f" (did you mean {near[0]!r}?)" if near else ""


@dataclass(frozen=True)
class FactSig:
    """What the grammar needs to know of a fact: its type and its arguments' types (`str`, `list`, ...)."""

    type: str
    args: Mapping[str, str] = field(default_factory=dict)


Catalog = Mapping[str, FactSig]


@dataclass(frozen=True)
class Node:
    kind: str  # lit | fact | not | neg | cmp | in | arith | nary | call | list
    type: str
    pos: int = field(default=0, compare=False)
    depth: int = field(default=1, compare=False)
    value: Any = None  # a literal's value; an operator or a name
    kids: tuple[Node, ...] = ()
    named: tuple[tuple[str, Any], ...] = ()  # a fact's literal arguments, in the order written


# -- tokens ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tok:
    kind: str  # num | dur | str | ts | name | op | end
    value: Any
    pos: int
    type: str = ""


_ONE = "<>!+-*/(),.[]="
_TWO = ("&&", "||", "==", "!=", "<=", ">=")
_DELIM = " \t\n\r,)]"


def _scan_string(src: str, i: int) -> tuple[Tok, int]:
    quote, out, j = src[i], [], i + 1
    while j < len(src):
        c = src[j]
        if c == quote:
            return Tok("str", "".join(out), i, STR), j + 1
        if c == "\\":
            j += 1
            esc = {"n": "\n", "t": "\t", "\\": "\\", '"': '"', "'": "'"}
            if j >= len(src) or src[j] not in esc:
                raise WhenError("a string escape is \\n \\t \\\\ \\\" or \\'", j)
            out.append(esc[src[j]])
        else:
            out.append(c)
        if len(out) > MAX_STRING:
            raise WhenError(f"a string is at most {MAX_STRING} characters", i)
        j += 1
    raise WhenError("this string is never closed", i)


def _is_digit(c: str) -> bool:
    return c.isascii() and c.isdigit()


def _number_end(src: str, i: int) -> int:
    """The end of the digits (and at most one '.') starting at ``i``."""
    j, seen_dot = i, False
    while j < len(src) and (_is_digit(src[j]) or (src[j] == "." and not seen_dot)):
        seen_dot = seen_dot or src[j] == "."
        j += 1
    return j


def _scan_duration(src: str, i: int) -> tuple[Tok, int]:
    """``90s``, ``15m``, ``2h30m``, ``1.5h``: numbers each followed by one of s m h d w."""
    total, k = 0.0, i
    while k < len(src) and (_is_digit(src[k]) or src[k] == "."):
        end = _number_end(src, k)
        if end >= len(src) or src[end] not in UNIT_S:
            break
        try:
            total += float(src[k:end]) * UNIT_S[src[end]]
        except ValueError:
            raise WhenError("a duration part is a number and one of s m h d w", k) from None
        k = end + 1
    if k < len(src) and (src[k].isalnum() or src[k] == "_"):
        raise WhenError("a duration is numbers with units s m h d w: 90s 15m 2h30m", i)
    return Tok("dur", total, i, DURATION), k


def _scan_number(src: str, i: int) -> tuple[Tok, int]:
    j = _number_end(src, i)
    text = src[i:j]
    if text.endswith(".") or len(text.replace(".", "")) > MAX_DIGITS:
        raise WhenError(f"a number has at most {MAX_DIGITS} digits and no trailing '.'", i)
    if j < len(src) and src[j] in UNIT_S:
        return _scan_duration(src, i)
    if j < len(src) and (src[j].isalpha() or src[j] == "_"):
        raise WhenError(
            f"{src[i : j + 1]!r}: a number is followed by a unit s m h d w, or nothing", i
        )
    return (
        (Tok("num", float(text), i, FLOAT), j)
        if "." in text
        else (Tok("num", int(text), i, INT), j)
    )


def _scan_timestamp(src: str, i: int) -> tuple[Tok, int]:
    j = i + 1
    while j < len(src) and src[j] not in _DELIM:
        j += 1
    text = src[i + 1 : j]
    if not text or len(text) > MAX_TIMESTAMP:
        raise WhenError("a timestamp is @ then an ISO time, e.g. @2026-12-01T09:00:00Z", i)
    try:
        at = clock.parse_ts(text, naive="refuse").timestamp()
    except (ValueError, OverflowError, OSError):
        raise WhenError(f"@{text} is not an ISO time with a zone (Z or +hh:mm)", i) from None
    return Tok("ts", at, i, TIMESTAMP), j


def _scan_word(src: str, i: int) -> tuple[Tok, int]:
    j = i
    while j < len(src) and src[j].isascii() and (src[j].isalnum() or src[j] == "_"):
        j += 1
    word = src[i:j]
    if word.startswith("_") or "__" in word:
        raise WhenError(f"{word!r}: a name may not start with an underscore or contain '__'", i)
    if len(word) > MAX_NAME:
        raise WhenError(f"a name is at most {MAX_NAME} characters", i)
    return Tok("name", word, i), j


def _scan_operator(src: str, i: int) -> tuple[Tok, int]:
    c = src[i]
    if src[i : i + 2] in _TWO:
        return Tok("op", src[i : i + 2], i), i + 2
    if c in _ONE:
        return Tok("op", c, i), i + 1
    if c in "&|":
        raise WhenError(f"use {c}{c} (or the word and/or)", i)
    why = (
        "only ASCII is allowed outside a string"
        if ord(c) > ASCII_MAX
        else "not part of the language"
    )
    raise WhenError(f"unexpected character {c!r} ({why})", i)


def _scanner(c: str) -> Callable[[str, int], tuple[Tok, int]]:
    if _is_digit(c):
        return _scan_number
    if c in "\"'":
        return _scan_string
    if c == "@":
        return _scan_timestamp
    if c.isascii() and (c.isalpha() or c == "_"):
        return _scan_word
    return _scan_operator


def tokenize(src: str) -> list[Tok]:
    if not isinstance(src, str):
        raise WhenError(f"a condition is text, not {type(src).__name__}")
    if len(src) > MAX_SOURCE:
        raise WhenError(
            f"a condition is at most {MAX_SOURCE} characters, this has {len(src)}", MAX_SOURCE
        )
    toks: list[Tok] = []
    i = 0
    while i < len(src):
        if src[i] in " \t\n\r":
            i += 1
            continue
        tok, i = _scanner(src[i])(src, i)
        toks.append(tok)
    toks.append(Tok("end", None, len(src)))
    return toks


# -- the parser (Pratt) ---------------------------------------------------------------------------

FUNCS: dict[str, tuple[int, int]] = {  # name -> (fewest, most) arguments
    "min": (1, MAX_ARGS),
    "max": (1, MAX_ARGS),
    "abs": (1, 1),
    "len": (1, 1),
    "contains": (2, 2),
    "startswith": (2, 2),
    "endswith": (2, 2),
    "any": (1, 1),
    "all": (1, 1),
    "days_since": (1, 1),
    "ratio": (2, 2),
}
_BP = {
    "or": 10,
    "||": 10,
    "and": 20,
    "&&": 20,
    "in": 40,
    "not in": 40,
    "+": 50,
    "-": 50,
    "*": 60,
    "/": 60,
}
for _op in COMPARE:
    _BP[_op] = 40
NOT_BP, NEG_BP = 30, 70


def _num_class(t: str) -> bool:
    return t in NUMERIC


def _arith_type(op: str, a: str, b: str) -> str:
    if op == "/" or FLOAT in (a, b):
        return FLOAT
    if a == b == DURATION and op in "+-":
        return DURATION
    if DURATION in (a, b) and op == "*" and INT in (a, b):
        return DURATION
    return INT if a == b == INT else FLOAT


def _all_numbers(types: list[str]) -> bool:
    return all(_num_class(t) for t in types)


def _text_or_list(types: list[str]) -> bool:
    return types[0] in (STR, LIST)


#: Per function: does it accept these argument types, and what type does it give.
_SIGNATURES: dict[str, tuple[Callable[[list[str]], bool], Callable[[list[str]], str]]] = {
    "min": (_all_numbers, lambda t: t[0] if len(set(t)) == 1 else FLOAT),
    "max": (_all_numbers, lambda t: t[0] if len(set(t)) == 1 else FLOAT),
    "abs": (_all_numbers, lambda t: t[0]),
    "len": (_text_or_list, lambda t: INT),
    "contains": (_text_or_list, lambda t: BOOL),
    "startswith": (lambda t: t == [STR, STR], lambda t: BOOL),
    "endswith": (lambda t: t == [STR, STR], lambda t: BOOL),
    "any": (lambda t: t[0] == LIST, lambda t: BOOL),
    "all": (lambda t: t[0] == LIST, lambda t: BOOL),
    "days_since": (lambda t: t[0] == TIMESTAMP, lambda t: FLOAT),
    "ratio": (_all_numbers, lambda t: FLOAT),
}


class _Builder:
    """Makes nodes under the limits, and checks the typing rules of operators: shared by the text
    parser and the declarative compiler, so the two forms cannot disagree."""

    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog
        self.nodes = 0

    def node(
        self, kind: str, type_: str, pos: int, *, value: Any = None, kids=(), named=()
    ) -> Node:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise WhenError(f"a condition is at most {MAX_NODES} terms", pos)
        depth = 1 + max((k.depth for k in kids), default=0)
        if depth > MAX_DEPTH:
            raise WhenError(f"a condition is at most {MAX_DEPTH} levels deep", pos)
        return Node(kind, type_, pos, depth, value, tuple(kids), tuple(named))

    def join(self, word: str, kids: Iterable[Node], pos: int) -> Node:
        """`and` / `or` of ``kids``: n-ary and flat, so a chain of three is ONE node however it was written."""
        flat: list[Node] = []
        for k in kids:
            if k.type != BOOL:
                raise WhenError(f"{word} needs true/false values, this is {k.type}", pos)
            if k.kind == "nary" and k.value == word:
                self.nodes -= 1  # merged into this one: it no longer counts
                flat.extend(k.kids)
            else:
                flat.append(k)
        if len(flat) > MAX_LIST:
            raise WhenError(f"{word} joins at most {MAX_LIST} terms", pos)
        return flat[0] if len(flat) == 1 else self.node("nary", BOOL, pos, value=word, kids=flat)

    def check_compare(self, op: str, tok: Tok, a: Node, b: Node) -> None:
        if _num_class(a.type) and _num_class(b.type):
            return
        equal_only = op in ("==", "!=")
        if a.type == b.type and (a.type == TIMESTAMP or (equal_only and a.type in (STR, BOOL))):
            return
        raise WhenError(f"cannot compare {a.type} {op} {b.type}", tok.pos)

    def membership(self, op: str, tok: Tok, left: Node, right: Node) -> Node:
        if right.type != LIST:
            raise WhenError(f"{op} needs a list on the right, this is {right.type}", tok.pos)
        if left.type == LIST:
            raise WhenError(f"{op} needs a single value on the left", tok.pos)
        for k in right.kids:
            same = left.type == k.type or (_num_class(left.type) and _num_class(k.type))
            if not same:
                raise WhenError(f"a list of {k.type} cannot hold a {left.type}", k.pos)
        return self.node("in", BOOL, tok.pos, value=op, kids=(left, right))


class _Parser(_Builder):
    def __init__(self, src: str, catalog: Catalog) -> None:
        super().__init__(catalog)
        self.toks, self.i = tokenize(src), 0
        self.nest = 0

    # -- plumbing
    def peek(self) -> Tok:
        return self.toks[self.i]

    def take(self) -> Tok:
        tok = self.toks[self.i]
        self.i += 1
        return tok

    def expect(self, op: str, what: str) -> Tok:
        tok = self.take()
        if tok.kind != "op" or tok.value != op:
            raise WhenError(f"expected {what}", tok.pos)
        return tok

    # -- grammar
    def expr(self, rbp: int) -> Node:
        self.nest += 1
        if self.nest > MAX_DEPTH:
            raise WhenError(f"a condition is at most {MAX_DEPTH} levels deep", self.peek().pos)
        try:
            left = self.nud(self.take())
            while True:
                tok = self.peek()
                op = self.infix_word(tok)
                if op is None or _BP[op] <= rbp:
                    return left
                self.take()
                if op == "not in":
                    self.take()  # the `in` of `not in`
                left = self.led(op, tok, left)
        finally:
            self.nest -= 1

    def infix_word(self, tok: Tok) -> str | None:
        if tok.kind == "op" and tok.value in _BP:
            return str(tok.value)
        if tok.kind == "name" and tok.value in ("and", "or", "in"):
            return str(tok.value)
        nxt = self.toks[self.i + 1] if self.i + 1 < len(self.toks) else None
        if (
            tok.kind == "name"
            and tok.value == "not"
            and nxt
            and nxt.kind == "name"
            and nxt.value == "in"
        ):
            return "not in"
        return None

    def nud(self, tok: Tok) -> Node:
        if tok.kind in ("num", "dur", "str", "ts"):
            return self.node("lit", tok.type, tok.pos, value=tok.value)
        if tok.kind == "end":
            raise WhenError("the condition ends where a value was expected", tok.pos)
        if tok.kind == "op":
            return self.nud_op(tok)
        return self.nud_name(tok)

    def nud_op(self, tok: Tok) -> Node:
        if tok.value == "(":
            inner = self.expr(0)
            self.expect(")", "a closing )")
            return inner
        if tok.value == "[":
            return self.list_literal(tok)
        if tok.value == "!":
            return self.negate(tok)
        if tok.value == "-":
            operand = self.expr(NEG_BP)
            if not _num_class(operand.type):
                raise WhenError(f"- needs a number, this is {operand.type}", tok.pos)
            return self.node("neg", operand.type, tok.pos, kids=(operand,))
        raise WhenError(f"{tok.value!r} cannot start a value", tok.pos)

    def negate(self, tok: Tok) -> Node:
        operand = self.expr(NOT_BP)
        if operand.type != BOOL:
            raise WhenError(f"not needs a true/false value, this is {operand.type}", tok.pos)
        return self.node("not", BOOL, tok.pos, kids=(operand,))

    def nud_name(self, tok: Tok) -> Node:
        word = tok.value
        if word in ("true", "false"):
            return self.node("lit", BOOL, tok.pos, value=word == "true")
        if word == "not":
            return self.negate(tok)
        if word == "facts":
            return self.fact_ref(tok)
        if word in FUNCS:
            return self.call(tok)
        known = [*FUNCS, *KEYWORDS]
        raise WhenError(
            f"unknown word {word!r}; facts are written facts.NAME{_nearest(word, known)}", tok.pos
        )

    def list_literal(self, open_: Tok) -> Node:
        items: list[Node] = []
        while not (self.peek().kind == "op" and self.peek().value == "]"):
            if len(items) >= MAX_LIST:
                raise WhenError(f"a list has at most {MAX_LIST} items", self.peek().pos)
            items.append(self.expr(0))
            if self.peek().kind == "op" and self.peek().value == ",":
                self.take()
            elif not (self.peek().kind == "op" and self.peek().value == "]"):
                raise WhenError("expected , or ] in the list", self.peek().pos)
        self.take()
        return self.node("list", LIST, open_.pos, kids=items)

    def fact_ref(self, tok: Tok) -> Node:
        self.expect(".", "facts.NAME")
        name = self.take()
        if name.kind != "name":
            raise WhenError("expected a fact name after facts.", name.pos)
        sig = self.catalog.get(name.value)
        if sig is None:
            raise WhenError(f"no fact {name.value!r}{_nearest(name.value, self.catalog)}", name.pos)
        named: list[tuple[str, Any]] = []
        if self.peek().kind == "op" and self.peek().value == "(":
            self.take()
            named = self.fact_args(name.value, sig)
        return self.node("fact", sig.type, tok.pos, value=name.value, named=named)

    def fact_args(self, fact: str, sig: FactSig) -> list[tuple[str, Any]]:
        out: list[tuple[str, Any]] = []
        while not (self.peek().kind == "op" and self.peek().value == ")"):
            key = self.take()
            if key.kind != "name":
                raise WhenError("an argument is name=value", key.pos)
            if key.value not in sig.args:
                raise WhenError(
                    f"fact {fact} has no argument {key.value!r}{_nearest(key.value, sig.args)}",
                    key.pos,
                )
            if any(k == key.value for k, _ in out):
                raise WhenError(f"argument {key.value!r} is given twice", key.pos)
            self.expect("=", "= after the argument name")
            lit = self.expr(NOT_BP)
            out.append((key.value, self.literal_of(lit, sig.args[key.value], key)))
            if len(out) > MAX_ARGS:
                raise WhenError(f"a fact takes at most {MAX_ARGS} arguments", key.pos)
            if self.peek().kind == "op" and self.peek().value == ",":
                self.take()
            elif not (self.peek().kind == "op" and self.peek().value == ")"):
                raise WhenError("expected , or ) after the argument", self.peek().pos)
        self.take()
        return out

    def literal_of(self, node: Node, want: str, key: Tok) -> Any:
        """A fact argument is a LITERAL (a value, or a list of them) of the declared type."""
        if node.kind == "lit":
            ok = (
                node.type == want
                or (want == FLOAT and node.type == INT)
                or (want == STR and node.type == STR)
            )
            if ok:
                return node.value
        if node.kind == "list" and want == LIST and all(k.kind == "lit" for k in node.kids):
            return [k.value for k in node.kids]
        raise WhenError(f"argument {key.value} is a literal {want}", node.pos)

    def call(self, tok: Tok) -> Node:
        self.expect("(", f"( after {tok.value}")
        args: list[Node] = []
        while not (self.peek().kind == "op" and self.peek().value == ")"):
            args.append(self.expr(0))
            if self.peek().kind == "op" and self.peek().value == ",":
                self.take()
            elif not (self.peek().kind == "op" and self.peek().value == ")"):
                raise WhenError("expected , or ) in the call", self.peek().pos)
        self.take()
        lo, hi = FUNCS[tok.value]
        if not lo <= len(args) <= hi:
            raise WhenError(
                f"{tok.value} takes {lo if lo == hi else f'{lo} to {hi}'} argument(s), got {len(args)}",
                tok.pos,
            )
        return self.node("call", self.func_type(tok, args), tok.pos, value=tok.value, kids=args)

    def func_type(self, tok: Tok, args: list[Node]) -> str:
        f, types = tok.value, [a.type for a in args]
        if f in ("any", "all") and (types[0] != LIST or any(k.type != BOOL for k in args[0].kids)):
            raise WhenError(f"{f} takes a list of true/false values", tok.pos)
        accepts, result = _SIGNATURES[f]
        if not accepts(types):
            raise WhenError(f"{f} cannot take ({', '.join(types)})", tok.pos)
        return result(types)

    def led(self, op: str, tok: Tok, left: Node) -> Node:
        if op in ("and", "&&", "or", "||"):
            word = "and" if op in ("and", "&&") else "or"
            return self.join(word, (left, self.expr(_BP[op])), tok.pos)
        right = self.expr(_BP[op])
        if op in ("in", "not in"):
            return self.membership(op, tok, left, right)
        if op in COMPARE:
            self.check_compare(op, tok, left, right)
            if self.peek().kind == "op" and self.peek().value in COMPARE:
                raise WhenError("comparisons do not chain: join them with and", self.peek().pos)
            return self.node("cmp", BOOL, tok.pos, value=op, kids=(left, right))
        for side in (left, right):
            if not _num_class(side.type):
                raise WhenError(f"{op} needs numbers, this is {side.type}", tok.pos)
        return self.node(
            "arith", _arith_type(op, left.type, right.type), tok.pos, value=op, kids=(left, right)
        )


def parse(source: str, catalog: Catalog) -> Node:
    """The typed AST of ``source`` against ``catalog``. Raises `WhenError`, nothing else, for ANY text."""
    p = _Parser(source, catalog)
    if p.peek().kind == "end":
        raise WhenError("the condition is empty", 0)
    root = p.expr(0)
    if p.peek().kind == "op" and p.peek().value == "=":
        raise WhenError("use == to compare; there is no assignment", p.peek().pos)
    if p.peek().kind != "end":
        raise WhenError(f"unexpected {p.peek().value!r} after a complete condition", p.peek().pos)
    if root.type != BOOL:
        raise WhenError(f"a condition is true or false, this is a {root.type}", root.pos)
    return root
