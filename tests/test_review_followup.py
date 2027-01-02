"""A delta round tells the reviewer that it is one, and what was reviewed before (Be9f860d946).

It named only the delta's files, as "in all", so reviewers reported the earlier commits' code and
tests as missing: three false HIGH findings on fix-B3b3ba22d4b, three more in trial 8."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers import git as _git
from review_delta_support import OK, _fix, _review, _setup

import ddflow.api.review as api
from ddflow.services import review as RV
from ddflow.services import review_manifest as RM


@pytest.fixture
def prompts(repo, tmp_path, monkeypatch):
    """The project of the delta tests; what each later request says is kept."""
    seen: list[str] = []

    def start(review_toml: str = "") -> list[str]:
        _setup(repo, tmp_path, review_toml)
        real = RV._chat

        def chat(rev, system, user, *a):
            seen.append(user)
            return real(rev, system, user, *a)

        monkeypatch.setattr(RV, "_chat", chat)
        return seen

    return start


def _said(prompt: str) -> str:
    """What stands before the diff, on one line."""
    return " ".join(prompt.partition("## Diff (part")[0].split())


def test_a_delta_names_the_commits_and_files_that_were_reviewed_before(repo, prompts):
    seen = prompts()
    assert _review(repo).exit == OK
    first = _said(seen[-1])
    assert "follow-up" not in first.lower() and "file(s) in all" in first
    head = _git(repo, "rev-parse", "--short=10", "feat").strip()
    _fix(repo, "test_x.py", "from x import x\n")
    _review(repo)
    said = _said(seen[-1])
    assert "This is a follow-up review" in said and head in said
    assert "work" in said, "the subject of the reviewed commit"
    assert "- big.py (+400 -0): new file" in said and "- x.py (+1 -0): new file" in said
    assert "do not report" in said and "as missing" in said
    assert "file(s) in all" not in said, "the manifest no longer calls the delta the whole change"


def test_a_file_of_both_is_named_when_only_a_part_of_it_is_sent(repo, prompts):
    seen = prompts()
    _review(repo)
    _fix(repo, "x.py", "x = 1  # FINDME\ny = 2\n")
    _review(repo)
    earlier = _said(seen[-1]).partition("reviewed before")[2]
    assert "- x.py (+2 -0): new file" in earlier


def test_a_file_that_is_whole_in_the_delta_is_not_called_reviewed(repo, prompts):
    seen = prompts()
    _review(repo)
    _fix(repo, "new.py", "n = 1\n")
    _review(repo)
    before = _said(seen[-1]).partition("Files reviewed before")[2].partition("## ")[0]
    assert "big.py" in before and "new.py" not in before


def test_the_note_stands_without_a_manifest_and_long_lists_are_cut(repo, prompts):
    seen = prompts("[review]\nmanifest_max_files = 0\n")
    _review(repo)
    _fix(repo)
    _review(repo)
    said = _said(seen[-1])
    assert "This is a follow-up review" in said and "2 file(s)" in said and "big.py" not in said
    assert "1 commit(s)" in said and " more" not in said.partition("Commits reviewed")[2]


def test_the_lists_follow_the_setting_of_the_manifest(repo, prompts):
    seen = prompts("[review]\nmanifest_max_files = 1\n")
    _fix(repo, "second.py")
    _review(repo)
    _fix(repo)
    _review(repo)
    said = _said(seen[-1])
    assert "2 commit(s)" in said and "and 1 more commit(s)" in said
    assert "3 file(s)" in said and "and 2 more file(s)" in said


def test_an_excluded_file_is_not_described(repo, prompts):
    seen = prompts('[review]\nexclude_globs = ["big.py"]\n')
    _review(repo)
    _fix(repo)
    _review(repo)
    said = _said(seen[-1])
    assert "This is a follow-up review" in said and "- big.py (" not in said


class _Reviewer:
    def __init__(self, name: str, *digests: str) -> None:
        self.reviewer = name
        self.findings = [type("F", (), {"digest": d})() for d in digests]


@pytest.mark.parametrize(
    ("mine", "record", "said"),
    [
        (["b", "c", "d"], ["a", "b", "c", "d"], "#2..#4"),
        (["a"], ["a", "b"], "#1..#1"),
        (["a", "d"], ["a", "b", "c", "d"], "#1, #4"),
    ],
    ids=["after an earlier one", "one", "apart"],
)
def test_the_numbers_to_triage_are_those_of_the_record(mine, record, said):
    """Trial 8: the open findings were #2 to #4 and the last line said #1..#3."""
    lines: list[str] = []
    best = _Reviewer("kimi", *mine)
    evidence = {"chunk_findings": [{"digest": d} for d in record]}
    api._say_triage_scope(lines.append, [best, _Reviewer("other")], best, evidence)
    assert lines == [f"triage addresses kimi's findings: {said}"]


def test_only_the_files_that_are_listed_are_described(monkeypatch):
    diff = "".join(f"diff --git a/f{n}.py b/f{n}.py\n--- a/f{n}.py\n+++ b/f{n}.py\n@@ -1 +1 @@\n-a\n+b\n" for n in range(9))  # fmt: skip
    asked: list[str] = []
    real = RM._summary
    monkeypatch.setattr(RM, "_summary", lambda fd, sec: asked.append(fd.path) or real(fd, sec))
    assert "and 7 more file(s)" in RM.build(diff, None, 2)
    assert RM.reviewed_before(diff, "", 2)[-1] == "- ... and 7 more file(s)"
    assert asked == ["f0.py", "f1.py"] * 2
