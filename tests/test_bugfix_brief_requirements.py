"""Every bug-fix task says what a fix owes (QA-bugfix-brief-three-requirements).

The wording is what every project gets, so it is pinned here word for word: the operator approves
a change of it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli

OWED = """\
A bug fix owes three things:
1. Build the first regression test from the bug's own recorded example (its summary, evidence \
and repro), and watch it FAIL on the unfixed code.
2. Add a test that inputs which worked before still work. Collect them from the project's tests, \
docs and records, not from memory.
3. If the fix refuses or changes anything that used to be accepted, say what, in the \
`implement` gate's evidence and in your final message. If it changes nothing else, say so there.

"""


@pytest.fixture(scope="module")
def filed(tmp_path_factory) -> tuple[Path, str]:
    """A project with one bug filed, and the body of the fix task filed for it."""
    repo = installed_project(tmp_path_factory.mktemp("p") / "p")
    code, out, err = run_cli(
        repo,
        "bug",
        "found",
        "--id",
        "B1",
        "--summary",
        "parse('') returns [] where [['']] is meant",
    )
    assert code == 0, out + err
    _code, out, _err = run_cli(repo, "--json", "show", "fix-B1")
    return repo, json.loads(out)["body"]


def test_a_fix_task_says_the_three_things_word_for_word(filed):
    assert OWED in filed[1], filed[1]


def test_the_rest_of_the_task_still_says_what_it_said(filed):
    body = filed[1]

    assert body.startswith("Fixes bug B1: parse('') returns [] where [['']] is meant")
    assert "Then `ddflow complete fix-B1 --regression-test <test>` closes the bug" in body
    assert "`ddflow bug fixed B1 --regression-test <test> --landed <sha>`" in body
    assert body.index(OWED) < body.index("Then `ddflow complete")


def test_the_launch_brief_of_the_fix_task_carries_them(filed):
    code, out, err = run_cli(filed[0], "brief", "--for-agent", "impl-1", "fix-B1")

    assert code == 0 and "A bug fix owes three things:" in out, out + err
    assert out.count("A bug fix owes three things:") == 1
