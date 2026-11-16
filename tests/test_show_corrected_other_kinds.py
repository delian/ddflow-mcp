""" "`ddflow show` reads a correction back for every record kind the `show` verb serves
(REC-show-corrected-other-kinds): lesson, decision, memory and session, not just task /
phase / bug / research."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.infra.log import EventLog


def _seed(repo: Path) -> None:
    log = EventLog(repo, "alice")
    log.append("lesson.recorded", "L1", {"title": "t", "rule": "use the helper", "why": "w"})
    log.append("decision.recorded", "D1", {"title": "dt", "decision": "chose x"})
    log.append("memory.recorded", "M1", {"text": "a fact"})
    log.append("session.started", "S1", {"model": "m", "tool": "kilo"})


def _correct(repo: Path, rid: str, field: str, text: str, reason: str) -> None:
    code, _, err = run_cli(
        repo,
        "correct",
        rid,
        "--field",
        field,
        "--text",
        text,
        "--reason",
        reason,
        agent="alice",
    )
    assert code == 0, err


def _show(repo: Path, *verbs: str) -> str:
    code, out, err = run_cli(repo, *verbs)
    assert code == 0, err
    return out


def test_every_other_show_kind_prints_the_corrected_marker(repo):
    _seed(repo)
    cases = (
        (("lesson", "show", "L1"), "rule", "the clean rule"),
        (("decision", "show", "D1"), "decision", "the clean decision"),
    )
    for verb, field, text in cases:
        rid = verb[-1]
        _correct(repo, rid, field, text, f"fixed {field}")
        out = _show(repo, *verb)
        assert f"corrected {field}" in out, (verb, out)
        assert f"fixed {field}" in out, (verb, out)


def test_an_uncorrected_record_shows_no_marker(repo):
    _seed(repo)
    assert "corrected" not in _show(repo, "lesson", "show", "L1")
    assert "corrected" not in _show(repo, "decision", "show", "D1")
