"""`decision applicable` answers with one short row per decision, within a size limit
(B-decision-applicable-prints-everything): every lane reads it into its context.

Ports and adapters: none new. The decisions are recorded in pytest's disposable repository.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_setup
from conftest import run_cli

LONG = "All of this text belongs to the decision itself. " * 40


def _ok(repo: Path, *argv: str) -> str:
    code, out, err = run_cli(repo, *argv)
    assert code == 0, f"{argv}: {out}{err}"
    return out


def _decide(repo: Path, did: str, globs: str, title: str = "") -> None:
    args = ["decision", "add", "--id", did, "--title", title or f"title of {did}"]
    _ok(repo, *args, "--decision", f"{did}: {LONG}", *(["--globs", globs] if globs else []))


@pytest.fixture
def project(repo: Path) -> Path:
    _ok(repo, "init")
    _ok(repo, "task", "add", "T1", "--title", "work", "--globs", "src/api/a.py")
    return repo


def test_the_default_answer_is_one_line_a_decision_without_the_text(project):
    _decide(project, "D-wide", "")
    _decide(project, "D-src", "src/**")
    _decide(project, "D-file", "src/api/a.py")
    text = _ok(project, "decision", "applicable", "T1")
    assert "All of this text" not in text
    lines = [ln for ln in text.splitlines() if ln.strip().startswith("[")]
    assert [ln.split("]")[0].strip(" [") for ln in lines] == ["D-file", "D-src", "D-wide"], text
    assert "src/api/a.py" in lines[0] and "project-wide" in lines[2], text
    assert "decision show" in text, text


def test_the_wire_answer_is_as_short_and_says_why(project):
    _decide(project, "D-src", "src/**")
    body = json.loads(_ok(project, "--json", "decision", "applicable", "T1"))
    assert body["applicable"] == [{"id": "D-src", "title": "title of D-src", "why": "src/**"}]
    assert body["left_out"] is None


def test_a_long_list_stops_at_the_limit_and_counts_what_it_left_out(project):
    run_setup(
        project,
        *[
            [
                *("decision", "add", "--id", f"D-{n:02}", "--globs", "src/**", "--new"),
                *("--title", f"decision {n} " + "long title " * 30),
                *("--decision", f"{n}: {LONG}"),
            ]
            for n in range(80)
        ],
    )
    text = _ok(project, "decision", "applicable", "T1")
    body = json.loads(_ok(project, "--json", "decision", "applicable", "T1"))
    shown = len(body["applicable"]) + len(body["project_wide"])
    assert len(text) < 8000 and len(json.dumps(body)) < 12000
    assert body["left_out"] == 80 - shown > 0
    assert f"{body['left_out']} more not shown" in text, text[-300:]


def test_show_still_prints_the_text(project):
    _decide(project, "D-src", "src/**")
    assert "All of this text" in _ok(project, "decision", "show", "D-src")
