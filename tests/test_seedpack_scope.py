"""What a lane's seed pack picks from the project (B6c7d5b756c, B5caeada2b6): the rules that govern
the item's files, the newest decisions, a lesson that fits, and a word on what was left out."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from lanes_fixture import T0, Log

from ddflow.core.budget import chars_for
from ddflow.core.model import fold
from ddflow.services.swarm import seedpack as S

FILES = "src/storage/*.py"


def _rule(root: Path, rid: str, *, globs=(), priority=50, body="do it") -> None:
    d = root / ".ddflow" / "rules"
    d.mkdir(parents=True, exist_ok=True)
    scope = f"globs = {list(globs)!r}\n".replace("'", '"') if globs else ""
    (d / f"{rid}.toml").write_text(
        f'id = "{rid}"\ntitle = "{rid} title"\nscope = "project"\npriority = {priority}\n{scope}\n{body}\n'
    )


def _log(decisions: int = 0, text: str = "use sqlite") -> Log:
    log = Log()
    log.task("X-1", FILES)
    for n in range(decisions):
        log.add(
            "decision.recorded", f"D-{n:02}", "lead", T0 + n,
            title=f"choice {n}", decision=text, globs=["src/storage/*"], decided_by="operator",
        )  # fmt: skip
    return log


def _input(log: Log, root: Path) -> S.SeedInput:
    return S.from_state(fold(list(log.events), strict=False), root, "X-1")


def test_only_the_rules_that_govern_the_files_are_picked_the_important_first(tmp_path):
    _rule(tmp_path, "r-a-docs", globs=["docs/**"], priority=99)
    _rule(tmp_path, "r-b-low", globs=["src/**"], priority=10)
    _rule(tmp_path, "r-c-high", globs=["src/storage/**"], priority=90)
    _rule(tmp_path, "r-d-always", priority=50)
    assert [r.id for r in _input(_log(), tmp_path).rules] == ["r-c-high", "r-d-always", "r-b-low"]


def test_the_newest_decisions_come_first(tmp_path):
    got = [d.id for d in _input(_log(12), tmp_path).decisions]
    assert got[:2] == ["D-11", "D-10"] and len(got) == 12


def test_a_lesson_with_an_empty_rule_brings_its_why_and_how(tmp_path):
    log = _log()
    log.add(
        "lesson.recorded", "L-1", "lead", T0,
        title="storage layout", rule="", why="two writers lost rows", how="hold the storage lock",
    )  # fmt: skip
    (lesson,) = _input(log, tmp_path).lessons
    assert "two writers lost rows" in lesson.body and "hold the storage lock" in lesson.body


def test_a_lesson_that_shares_no_word_with_the_item_is_left_out(tmp_path):
    log = _log()
    log.add("lesson.recorded", "L-1", "lead", T0, title="unrelated", rule="zzzz qqqq")
    assert _input(log, tmp_path).lessons == ()


def test_many_long_decisions_do_not_push_out_every_rule_and_lesson(tmp_path):
    log = _log(12, "word " * 400)
    log.add("lesson.recorded", "L-1", "lead", T0, title="storage layout", rule="keep it flat")
    _rule(tmp_path, "r-c", globs=["src/**"], body="split " * 300)
    seed = S.build(_input(log, tmp_path))
    shown = dict(seed.sections)
    assert 'id="D-11"' in shown["decisions"]
    assert 'id="r-c"' in shown["rules"] and 'id="L-1"' in shown["lessons"]
    assert [n for n, _t in seed.sections] == ["item", "decisions", "rules", "lessons"]
    assert len(S.render(seed)) <= chars_for(S.DEFAULT.max_tokens)


def test_what_is_left_out_is_counted_with_the_command_that_shows_it(tmp_path):
    log = _log(12)
    for n in range(9):
        _rule(tmp_path, f"r-{n}", globs=["src/**"])
    text = S.render(S.build(_input(log, tmp_path)))
    assert "4 more decision(s): `ddflow decision applicable X-1`" in text
    assert "2 more rule(s): `ddflow rule list`" in text
    assert "lesson" not in text.splitlines()[-1]


def test_nothing_left_out_says_nothing(tmp_path):
    text = S.render(S.build(_input(_log(1), tmp_path)))
    assert "more" not in text.splitlines()[-1]


@pytest.mark.parametrize("tokens", [400, 700, 1500])
def test_the_line_about_the_rest_stays_inside_the_budget(tmp_path, tokens):
    log = _log(12, "word " * 100)
    text = S.render(S.build(_input(log, tmp_path), S.Knobs(max_tokens=tokens)))
    assert "more decision(s)" in text and len(text) <= chars_for(tokens)


def _pack(decision: str = "word " * 2000, **over):
    short = {"rules": (S.Rec("r-1", "r", "short"),), "lessons": (S.Rec("L-1", "l", "short"),)}
    return S.SeedInput(
        item_id="X-1", decisions=(S.Rec("D-1", "d", decision, trust="operator"),), **short | over
    )


def test_a_long_first_decision_leaves_room_for_the_first_rule_and_lesson():
    seed = S.build(_pack(), S.Knobs(entry_chars=100_000), redact=str)
    assert [n for n, _t in seed.sections] == ["item", "decisions", "rules", "lessons"]
    assert len(S.render(seed)) <= chars_for(S.DEFAULT.max_tokens)


@pytest.mark.parametrize("tokens", range(110, 420, 10))
def test_whatever_is_left_out_is_said_at_every_budget(tokens):
    knobs = S.Knobs(max_tokens=tokens)
    seed = S.build(_pack(), knobs, redact=str)
    text = S.render(seed)
    assert len(text) <= chars_for(tokens)
    shown = dict(seed.sections)
    room = chars_for(tokens) - len(S.render(S.Seed(seed.preamble, seed.sections[:1])))
    everything = S._rest_line("X-1", {"decisions": 1, "rules": 1, "lessons": 1}, {})
    if len(shown) < 4 and room > len(everything):
        assert seed.more


def test_only_the_line_that_is_printed_is_reserved():
    ten = tuple(S.Rec(f"R-{n}", "t", "b") for n in range(10))
    inp = S.SeedInput(item_id="X-1", decisions=ten, rules=ten[:1], lessons=ten[:1])
    one = S.Knobs(max_decisions=1)
    wide = S.build(inp, one, redact=str)
    exact = -(-len(S.render(wide)) // chars_for(1))
    tight = S.build(inp, replace(one, max_tokens=exact + 1), redact=str)
    assert [n for n, _t in tight.sections] == ["item", "decisions", "rules", "lessons"]
    assert tight.sections == wide.sections


def test_a_capped_entry_is_not_said_to_be_left_out_for_want_of_room():
    ten = tuple(S.Rec(f"R-{n}", "t", "b") for n in range(10))
    seed = S.build(S.SeedInput(item_id="X-1", lessons=ten), redact=str)
    assert "4 more lesson(s)" in seed.more and "want of room" not in seed.more


def test_a_handoff_note_that_found_no_room_is_said():
    seed = S.build(_pack(handoff="note " * 300), S.Knobs(max_tokens=200), redact=str)
    assert "handoff" not in dict(seed.sections) and "handoff" in seed.more


def test_a_short_word_the_item_shares_with_a_lesson_is_enough(tmp_path):
    log = Log()
    log.add("task.added", "X-1", "lead", T0 - 1, title="Fix CI", body="", globs=[], needs=[])
    log.add("lesson.recorded", "L-1", "lead", T0, title="CI runners", rule="pin them")
    assert [x.id for x in _input(log, tmp_path).lessons] == ["L-1"]


def _line(name: str, rec: S.Rec, body: int) -> int:
    return len(S.fence_line(S._KIND[name], rec, str, body, 10**9)) + S._head(name)


@pytest.mark.parametrize("spare", [0, 1, 20, 60])
def test_a_first_entry_that_fits_in_priority_order_is_never_lost_to_the_fair_share(spare):
    d = S.Rec("D-" + "1" * 40, "", "x" * 80, trust="operator")  # the longest smallest form
    r = S.Rec("r", "", "y" * 10)
    pools = {"decisions": ((d,), 600), "rules": ((r,), 600), "lessons": ((), 600)}
    room = _line("decisions", d, 0) + spare
    lines, dropped = S._fill(pools, room, str)
    assert "decisions" in lines and d.id not in dropped


def test_a_later_entry_never_takes_the_room_of_a_first_one():
    d0, d1 = (S.Rec(f"D-{n}", "", "x" * 400, trust="operator") for n in range(2))
    r = S.Rec("r-1", "", "y" * 400)
    pools = {"decisions": ((d0, d1), 600), "rules": ((r,), 600), "lessons": ((), 600)}
    room = _line("rules", r, 0) + _line("decisions", d0, 0) + 5
    lines, dropped = S._fill(pools, room, str)
    assert set(lines) == {"decisions", "rules"} and dropped == ["D-1"]
