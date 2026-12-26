"""What a lane's seed pack picks from the project (B6c7d5b756c, B5caeada2b6): the rules that govern
the item's files, the newest decisions, a lesson that fits, and a word on what was left out."""

from __future__ import annotations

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
