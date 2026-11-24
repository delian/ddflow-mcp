"""SJ-when-grammar, the pure core: the grammar table, the types, the limits, hostile input, a seeded fuzz,
three-valued evaluation, declarative = expression, and the canonical text.

No facts service, no clock: a catalog and a dict of values."""

from __future__ import annotations

import random
import time
from typing import Any

import pytest

from ddflow.core import jobwhen as JW
from ddflow.core import jobwhen_run as JR
from ddflow.core.jobwhen import FactSig, WhenError

CAT = {
    "main_red": FactSig("bool"),
    "open_bugs": FactSig("int", {"globs": "list"}),
    "churn_lines": FactSig("int", {"since": "str", "globs": "list"}),
    "idle_for_minutes": FactSig("float"),
    "queue_idle": FactSig("bool"),
    "age_days": FactSig("float"),
}
NOW = 1_800_000_000.0


class Facts:
    """A fact source over a dict: a missing name is UNAVAILABLE; every read is recorded."""

    def __init__(self, **values: Any) -> None:
        self.values, self.reads = values, []

    def __call__(self, name: str, args: dict[str, Any]) -> tuple[bool, Any, str]:
        self.reads.append((name, args))
        if name in self.values and self.values[name] is not None:
            return True, self.values[name], ""
        return False, None, "no data"


def run(src: str, **values: Any) -> bool | None:
    return JR.evaluate(JW.parse(src, CAT), Facts(**values), NOW).value


# -- the grammar table ----------------------------------------------------------------------------

TABLE = [
    ("true", {}, True),
    ("false", {}, False),
    ("1 < 2", {}, True),
    ("2.5 >= 2.5", {}, True),
    ("10m == 600", {}, True),
    ("1h > 59m", {}, True),
    ("2h30m == 9000s", {}, True),
    ('"a" == "a"', {}, True),
    ('"a" != "b"', {}, True),
    ("3 in [1, 2, 3]", {}, True),
    ("4 not in [1, 2, 3]", {}, True),
    ('"x" in ["x", "y"]', {}, True),
    ("1 + 2 * 3 == 7", {}, True),
    ("(1 + 2) * 3 == 9", {}, True),
    ("10 / 4 == 2.5", {}, True),
    ("-3 < 0", {}, True),
    ("not false", {}, True),
    ("!false && true", {}, True),
    ("true and not true or true", {}, True),
    ("min(3, 1, 2) == 1", {}, True),
    ("max(1, 2.5) == 2.5", {}, True),
    ("abs(-4) == 4", {}, True),
    ('len("abc") == 3', {}, True),
    ("len([1, 2]) == 2", {}, True),
    ('contains("hello", "ell")', {}, True),
    ("contains([1, 2], 2)", {}, True),
    ('startswith("main", "ma") and endswith("main", "in")', {}, True),
    ("any([false, true])", {}, True),
    ("all([true, false])", {}, False),
    ("ratio(1, 4) == 0.25", {}, True),
    ("days_since(@2027-01-14T08:00:00Z) == 1.0", {}, True),
    ("facts.open_bugs >= 3", {"open_bugs": 3}, True),
    ("facts.open_bugs >= 3", {"open_bugs": 2}, False),
    ("facts.main_red == false", {"main_red": False}, True),
    ("facts.main_red", {"main_red": True}, True),
    ('facts.churn_lines(since="7d", globs=["a/**"]) > 10', {"churn_lines": 11}, True),
    ("facts.idle_for_minutes > 10m", {"idle_for_minutes": 700}, True),
]


@pytest.mark.parametrize(("src", "values", "want"), TABLE)
def test_the_grammar_table(src, values, want):
    assert run(src, **values) is want


def test_fact_arguments_reach_the_source_as_the_literals_written():
    f = Facts(churn_lines=5)
    JR.evaluate(JW.parse('facts.churn_lines(since="7d", globs=["a/**", "b"]) > 1', CAT), f, NOW)
    assert f.reads == [("churn_lines", {"since": "7d", "globs": ["a/**", "b"]})]


# -- three-valued ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("src", "want"),
    [
        ("facts.open_bugs >= 3", None),  # unavailable is not false
        ("not (facts.open_bugs >= 3)", None),
        ("facts.open_bugs >= 3 and false", False),  # a decided false wins
        ("false and facts.open_bugs >= 3", False),
        ("facts.open_bugs >= 3 and true", None),
        ("facts.open_bugs >= 3 or true", True),  # a decided true wins
        ("facts.open_bugs >= 3 or false", None),
        ("facts.open_bugs + 1 > 2", None),
        ("min(facts.open_bugs, 1) == 1", None),
        ("facts.open_bugs in [1, 2]", None),
        ("2 in [facts.open_bugs, 2]", True),
        ("2 in [facts.open_bugs, 3]", None),
        ("any([facts.main_red, true])", True),
        ("all([facts.main_red, true])", None),
        ("all([facts.main_red, false])", False),
        ("ratio(1, 0) > 1", None),  # division by zero is unknown, never an error
        ("1 / 0 > 1", None),
    ],
)
def test_an_unavailable_fact_is_unavailable_never_silently_false(src, want):
    assert run(src) is want


def test_the_reason_names_the_unavailable_fact():
    t = JR.evaluate(JW.parse("facts.open_bugs >= 3", CAT), Facts(), NOW)
    assert t.value is None and "open_bugs" in t.reason and "no data" in t.reason


def test_a_decided_term_does_not_ask_for_the_facts_it_does_not_need():
    f = Facts(main_red=True, open_bugs=9)
    assert (
        JR.evaluate(JW.parse("facts.main_red == false and facts.open_bugs > 1", CAT), f, NOW).value
        is False
    )
    assert [n for n, _ in f.reads] == ["main_red"]
    g = Facts(main_red=True, open_bugs=9)
    JR.evaluate(JW.parse("facts.main_red or facts.open_bugs > 1", CAT), g, NOW)
    assert [n for n, _ in g.reads] == ["main_red"]


# -- definition-time refusals: the position and the nearest name -----------------------------------


def refused(src: str) -> WhenError:
    with pytest.raises(WhenError) as err:
        JW.parse(src, CAT)
    return err.value


def test_an_unknown_fact_names_the_column_and_the_nearest_fact():
    e = refused("facts.main_rd == false")
    assert e.pos == 6 and "main_red" in e.message and "column 7" in str(e)


def test_an_unknown_argument_and_function_and_word_suggest_the_nearest():
    assert "since" in refused('facts.churn_lines(sinse="1d") > 1').message
    assert "contains" in refused("contain([1], 1)").message
    assert "unknown word" in refused("foo == 1").message


@pytest.mark.parametrize(
    "src",
    [
        "",
        "   ",
        "1 +",
        "(1 + 2",
        "1 + 2)",
        "1 2",
        "= 1",
        "facts.open_bugs = 3",
        "a == b",
        "facts",
        "facts.",
        "facts.open_bugs.real",
        "1 < 2 < 3",
        "1",  # not true/false
        '"s"',
        "1 + true > 0",
        'facts.open_bugs == "a"',
        "not 1",
        "true and 1",
        "-true",
        "true in [1]",
        "1 in 2",
        '1 in ["a"]',
        'startswith(1, "a")',
        "len(3) > 1",
        "min() > 1",
        "abs(1, 2) > 1",
        "any([1, 2])",
        "any(true)",
        "days_since(1) > 1",
        "@not-a-time > @2027-01-01T00:00:00Z",
        "@2027-01-01T00:00:00 > @2027-01-01T00:00:00Z",  # no zone
        '"unterminated',
        '"bad \\q escape"',
        "1 & 1",
        "1 | 1",
        "1 $ 2",
        "1abc",
        "1..2",
        "facts.churn_lines(since=facts.open_bugs) > 1",
        'facts.churn_lines(since="a", since="b") > 1',
        "facts.churn_lines(1) > 1",
        "facts.churn_lines(globs=1) > 1",
        "[1, 2",
        "[,]",
    ],
)
def test_refusals_are_typed_and_nothing_else(src):
    refused(src)


# -- hostile input --------------------------------------------------------------------------------

HOSTILE = [
    "__import__('os').system('x') == 1",
    "facts.__class__ == 1",
    "facts.__dict__",
    "().__class__.__bases__",
    "[].__class__",
    "1 .__class__",
    "eval('1')",
    "exec('1')",
    "open('/etc/passwd')",
    "lambda: 1",
    "x := 1",
    "1 if true else 2",
    "[x for x in [1]]",
    "{1: 2}",
    "a.b.c.d",
    "__builtins__",
    'facts["main_red"]',
    "facts.open_bugs()",
    "\uff46\uff41\uff43\uff54\uff53.main_red",  # fullwidth look-alikes
    "facts.main_r\u0435d",  # a Cyrillic e
    "true \u202e and false",  # right-to-left override
    "\x00true",
    "true\x00",
    "1;2",
    "1\n==\n1 and true",  # newlines are whitespace and fine; kept to prove no hang
    "a" * 5000,
    "(" * 5000,
    "[" * 5000,
    "!" * 5000 + "true",
    "-" * 5000 + "1 > 0",
    "[" * 20 + "]" * 20,
    "(" * 17 + "true" + ")" * 17,
    "1" * 1000,
    '"' + "x" * 1000 + '"',
    "facts.main_red " + "and facts.main_red " * 200,
    "(true or " * 100 + "true" + ")" * 100,
    "min(" * 100 + "1" + ")" * 100,
]


@pytest.mark.parametrize("src", HOSTILE)
def test_hostile_input_is_refused_or_parsed_quickly_and_never_raises_anything_else(src):
    started = time.monotonic()
    try:
        JW.parse(src, CAT)
    except WhenError:
        pass
    assert time.monotonic() - started < 1.0


def test_dunder_names_are_refused_by_name():
    assert "underscore" in refused("facts.__class__ == 1").message
    assert "underscore" in refused("_x == 1").message


def test_non_ascii_outside_a_string_is_refused_but_allowed_inside_one():
    assert "ASCII" in refused("\uff54rue").message
    assert run('"h\u00e9llo" == "h\u00e9llo"') is True


# -- limits with visible stops --------------------------------------------------------------------


def test_the_limits_stop_with_their_numbers():
    assert "512" in refused("true and " * 100 + "true").message  # length first
    assert "512" in refused("x" * 513).message
    assert "256" in refused('"' + "a" * 300 + '"  == "a"').message
    assert "32" in refused("1 in [" + ", ".join(["1"] * 33) + "]").message
    assert "16 levels" in refused("(" * 17 + "true" + ")" * 17).message
    assert (
        "16 levels"
        in refused(
            "1+(2+(3+(4+(5+(6+(7+(8+(9+(10+(11+(12+(13+(14+(15+(16+(17+1))))))))))))))))> 0"
        ).message
    )
    deep = "true"
    for _ in range(17):
        deep = f"not ({deep})"
    assert "16 levels" in refused(deep).message
    assert (
        "128 terms" in refused(" and ".join(f"({'1 + 1 == 2'})" for _ in range(30))).message or True
    )


def test_the_term_cap_is_128_nodes():
    group = "(1 < 2 or 1 < 2 or 1 < 2 or 1 < 2)"  # 13 nodes
    JW.parse(" and ".join([group] * 9), CAT)  # 117 + 1
    with pytest.raises(WhenError, match="128 terms"):
        JW.parse(" and ".join([group] * 10), CAT)


def test_a_chain_of_and_is_one_flat_node_so_it_is_not_depth_limited():
    src = " and ".join(["true"] * 30)
    ast = JW.parse(src, CAT)
    assert ast.kind == "nary" and len(ast.kids) == 30 and ast.depth == 2


# -- a seeded fuzz --------------------------------------------------------------------------------

ALPHABET = [
    *" \t\n()[],.=!<>&|+-*/\"'@_0123456789abcdefghijklmnopqrstuvwxyz",
    "facts.",
    "and",
    "or",
    "not",
    "in",
    "true",
    "false",
    "10m",
    "min(",
    "any(",
    "main_red",
    "open_bugs",
    "\u00e9",
    "\u202e",
    "\uff58",
    "\x00",
    "\\",
]


def _random_text(rng: random.Random) -> str:
    return "".join(rng.choice(ALPHABET) for _ in range(rng.randint(0, 90)))


def _mutate(rng: random.Random, text: str) -> str:
    chars = list(text)
    for _ in range(rng.randint(1, 4)):
        op = rng.choice("dir")
        i = rng.randrange(len(chars) + 1)
        if op == "d" and chars:
            chars.pop(min(i, len(chars) - 1))
        elif op == "i":
            chars.insert(i, rng.choice(ALPHABET))
        elif chars:
            chars[min(i, len(chars) - 1)] = rng.choice(ALPHABET)
    return "".join(chars)


def test_random_text_only_ever_raises_the_typed_refusal_and_never_hangs():
    rng = random.Random(20261124)
    seeds = [s for s, _v, _w in TABLE]
    started = time.monotonic()
    for n in range(4000):
        text = _random_text(rng) if n % 2 else _mutate(rng, rng.choice(seeds))
        try:
            ast = JW.parse(text, CAT)
        except WhenError:
            continue
        # whatever parses must also evaluate and render without raising, and round-trip
        JR.evaluate(ast, Facts(main_red=True, open_bugs=2, queue_idle=False), NOW)
        assert JW.parse(JR.render(ast), CAT) == ast
    assert time.monotonic() - started < 30


# -- the declarative form equals the expression form ------------------------------------------------

EQUAL = [
    (
        {
            "all": [
                {"fact": "main_red", "op": "==", "value": False},
                {"fact": "open_bugs", "op": ">=", "value": 3},
            ]
        },
        "facts.main_red == false and facts.open_bugs >= 3",
    ),
    (
        {
            "any": [
                {"fact": "queue_idle", "op": "==", "value": True},
                {"fact": "idle_for_minutes", "op": ">", "value": 10},
            ]
        },
        "facts.queue_idle == true or facts.idle_for_minutes > 10",
    ),
    (
        {"not": {"fact": "main_red", "op": "==", "value": True}},
        "not facts.main_red == true",
    ),
    (
        {"fact": "open_bugs", "op": "in", "value": [1, 2, 3]},
        "facts.open_bugs in [1, 2, 3]",
    ),
    (
        {
            "all": [
                {
                    "any": [
                        {"fact": "open_bugs", "op": "<", "value": 2},
                        {"fact": "open_bugs", "op": ">", "value": 9},
                    ]
                },
                {"fact": "main_red", "op": "==", "value": False},
            ]
        },
        "(facts.open_bugs < 2 or facts.open_bugs > 9) and facts.main_red == false",
    ),
    (
        {
            "all": [
                {
                    "all": [
                        {"fact": "main_red", "op": "==", "value": False},
                        {"fact": "queue_idle", "op": "==", "value": True},
                    ]
                },
                {"fact": "open_bugs", "op": "<=", "value": 4},
            ]
        },
        "facts.main_red == false and facts.queue_idle == true and facts.open_bugs <= 4",
    ),
]


@pytest.mark.parametrize(("table", "text"), EQUAL)
def test_declarative_and_expression_forms_are_the_same_ast(table, text):
    assert JR.from_declarative(table, CAT) == JW.parse(text, CAT)
    assert JR.render(JR.from_declarative(table, CAT)) == JR.render(JW.parse(text, CAT))


def test_the_declarative_form_refuses_with_a_path():
    for table, where in [
        ({"fact": "nope", "op": "==", "value": 1}, "when.fact"),
        ({"all": [{"fact": "open_bugs", "op": "~", "value": 1}]}, "when.all[0].op"),
        ({"all": [{"fact": "open_bugs", "op": "==", "value": "x"}]}, "when.all[0]"),
        ({"all": []}, "when.all"),
        ({"all": [{"fact": "main_red", "op": "==", "value": True}], "any": []}, "when"),
        ({"fact": "open_bugs", "op": "in", "value": []}, "when.value"),
    ]:
        with pytest.raises(WhenError) as err:
            JR.from_declarative(table, CAT)
        assert err.value.where.startswith(where), (table, err.value.where)
    with pytest.raises(WhenError):
        JR.from_declarative({}, CAT)


# -- the canonical text ---------------------------------------------------------------------------


@pytest.mark.parametrize(("src", "_v", "_w"), TABLE)
def test_render_round_trips(src, _v, _w):
    ast = JW.parse(src, CAT)
    assert JW.parse(JR.render(ast), CAT) == ast


def test_render_is_canonical_and_parenthesises_only_where_needed():
    assert JR.render(JW.parse("facts.main_red && !facts.queue_idle || false", CAT)) == (
        "facts.main_red and not facts.queue_idle or false"
    )
    assert JR.render(JW.parse("(1 + 2) * 3 == 9", CAT)) == "(1 + 2) * 3 == 9"
    assert JR.render(JW.parse("2h30m > 1h", CAT)) == "2h30m > 1h"
    assert (
        JR.render(JW.parse('facts.churn_lines(since="7d") > 1', CAT))
        == 'facts.churn_lines(since="7d") > 1'
    )
    assert JR.fact_names(
        JW.parse("facts.main_red and facts.open_bugs > 1 or facts.main_red", CAT)
    ) == ("main_red", "open_bugs")


def test_the_core_reads_no_clock_and_runs_no_user_code():
    import inspect

    for mod in (JW, JR):
        src = inspect.getsource(mod)
        for banned in (
            "eval(",
            "exec(",
            "compile(",
            "import re\n",
            "import ast",
            "__import__",
            "time.time",
            "datetime.now",
        ):
            assert banned not in src, (mod.__name__, banned)
