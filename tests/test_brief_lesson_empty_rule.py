"""B69a9a4d431: a lesson with an empty `rule` showed only its title in the brief.

17 of 132 lessons carry their action in `why` or `how` and have no `rule`; the brief printed
`**title** — ` and nothing, so the lesson could not drive anything. The brief (and the launch
brief) now shows a bounded why/how snippet when the rule is empty, and `lesson add` says so
when it records one without a rule.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import lifecycle
from ddflow.config import Config
from ddflow.infra.log import EventLog

WHY = "a rotation without a flush lost writes in the zebra cache"
HOW = "call flush() on the zebra cache, then rotate it"


def _project(repo: Path, **lesson) -> None:
    assert run_cli(repo, "init")[0] == 0
    (repo / "CLAUDE.md").write_text("# rules\n")
    log = EventLog(repo, "a1")
    log.append(
        "task.added",
        "MINE",
        {"title": "rotate the zebra cache", "kind": "task", "globs": ["src/zebra/*"]},
    )
    log.append(
        "lesson.recorded",
        "L-zebra",
        {"title": "rotate the zebra cache only after a flush", **lesson},
    )


def _lesson_line(text: str) -> str:
    return next(ln for ln in text.splitlines() if 'id="L-zebra"' in ln)


def test_the_brief_shows_the_why_of_a_lesson_with_no_rule(repo):
    _project(repo, why=WHY)
    line = _lesson_line(lifecycle.brief(repo, item="MINE", agent="a1").data["text"])
    assert WHY in line, line


def test_the_brief_shows_why_and_how_when_both_are_there(repo):
    _project(repo, why=WHY, how=HOW)
    line = _lesson_line(lifecycle.brief(repo, item="MINE", agent="a1").data["text"])
    assert WHY in line and "flush()" in line, line


def test_the_launch_brief_shows_it_too(repo):
    _project(repo, how=HOW)
    code, out, err = run_cli(repo, "brief", "--for-agent", "sub-1", "MINE")
    assert code == 0, err
    assert HOW in _lesson_line(out), out


def test_a_rule_still_wins_and_the_snippet_is_bounded(repo):
    _project(repo, rule="flush first", why=WHY * 40)
    line = _lesson_line(lifecycle.brief(repo, item="MINE", agent="a1").data["text"])
    assert "flush first" in line and WHY not in line, line
    from ddflow.services import lesson_snippet as LS

    cut = Config.load().lessons.snippet_chars
    assert len(LS.snippet({"why": WHY * 40}, cut)) <= cut  # the label counts


def test_nothing_to_show_stays_empty():
    from ddflow.services import lesson_snippet as LS

    assert LS.snippet({"title": "t"}, 320) == ""


def test_lesson_add_without_a_rule_warns_and_still_records(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(
        repo, "lesson", "add", "--id", "L-norule", "--title", "flush before rotate", "--why", WHY
    )
    assert code == 0, err
    assert "no --rule" in out + err, out + err
    code, out, err = run_cli(
        repo, "lesson", "add", "--id", "L-rule", "--title", "flush then rotate", "--rule", "flush"
    )
    assert code == 0 and "no --rule" not in out + err


def test_lesson_add_with_no_text_at_all_says_the_brief_shows_only_the_title(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(repo, "lesson", "add", "--id", "L-bare", "--title", "flush first")
    assert code == 0, err
    assert "only this lesson's title" in out + err, out + err
    assert "why/how snippet instead" not in out + err
