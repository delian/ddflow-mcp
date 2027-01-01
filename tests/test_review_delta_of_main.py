"""B8ca129cd14: `merge` refused a review as stale because main had changed a file the item changes
too, and `review --delta`, the call it names, answered "nothing changed": with the rounds used up
only the operator could free the item. Such a delta now reviews what main changed in those files. It
costs no round of `[review].max_rounds` (operator, Q5ccee8fec6), one with a change of the item's does."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import pass_pipeline
from helpers import checks_have_commands, git, run_checks
from test_stop_protocol import AGENT, _as, _claimed, _item

import ddflow.api.review as api
from ddflow.api.review import delta
from ddflow.services.gates.rounds import rounds_used

BODY = [f"line_{n} = {n}\n" for n in range(40)]
MINE = "mine = line_0\n"
FAKE = """#!/bin/sh
cat > "{seen}"
if grep -q '^+.*BREAKS' "{seen}"; then
  printf 'FINDING HIGH a.py:1\\nthe item relies on what main changed\\n\\nSTATUS: FINDINGS 1\\n'
else
  echo 'STATUS: NO FINDINGS'
fi
"""


class Case:
    def __init__(self, repo: Path, tree: Path, seen: Path) -> None:
        self.repo, self.tree, self._seen = repo, tree, seen

    def sent(self) -> str:
        """The lines of the diff the reviewer was last sent; nothing when it was not asked."""
        text = self._seen.read_text() if self._seen.exists() else ""
        self._seen.unlink(missing_ok=True)
        return "\n".join(ln for ln in text.splitlines() if ln[:1] in "+-" or "diff --git" in ln)

    def review(self, **kw):
        return api.review(self.repo, gate="critic", item="T1", agent=AGENT, **kw)

    def main_changes(self, line: str) -> None:
        (self.repo / "a.py").write_text("".join([line, *BODY[1:]]))
        (self.repo / "theirs.py").write_text(f"theirs = 1  # {line}")
        git(self.repo, "add", "a.py", "theirs.py")
        git(self.repo, "commit", "-qm", "main changes the file too")
        git(self.tree, "merge", "-q", "--no-edit", git(self.repo, "rev-parse", "HEAD"))

    def merge(self) -> tuple[int, str]:
        pass_pipeline(self.repo, "T1", omit=("merge", "critic"))
        run_checks(self.repo, AGENT)
        code, out, err = _as(self.repo, AGENT, "merge", "T1")
        return code, " ".join((out + err).split())

    def used(self) -> int:
        return rounds_used(_item(self.repo), "critic")

    def outcome(self) -> str:
        return _item(self.repo).gates["critic"].outcome


@pytest.fixture
def reviewed(repo, tmp_path) -> Case:
    """T1 changed the end of a.py and its critic passed with the only round there is."""
    (repo / "a.py").write_text("".join(BODY))
    git(repo, "add", "a.py")
    git(repo, "commit", "-qm", "a file of main")
    _claimed(repo, "OTHER", globs="other.py")  # adopts the project
    cli, seen = tmp_path / "reviewer", tmp_path / "seen"
    cli.write_text(FAKE.format(seen=seen))
    cli.chmod(0o755)
    with (repo / ".ddflow" / "config.toml").open("a", encoding="utf-8") as file:
        file.write(
            f'\n[review]\nmax_rounds = 1\n\n[[reviewer]]\nname = "fake"\nkind = "command"\n'
            f'command = "{cli}"\nmodel = "gemini-2.5-pro"\ngates = ["critic"]\n'
        )
    checks_have_commands(repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a reviewer")
    tree = _claimed(repo, "T1", globs="a.py")
    (tree / "a.py").write_text("".join([*BODY, MINE]))
    git(tree, "commit", "-qam", "the item's line")
    case = Case(repo, tree, seen)
    assert case.review().data["outcome"] == "passed"
    assert MINE.strip() in case.sent() and case.used() == 1
    return case


def test_a_delta_after_a_sync_reviews_what_main_changed_in_the_items_files(reviewed):
    reviewed.main_changes("line_0 = 100\n")
    code, text = reviewed.merge()
    assert code == 3 and "critic evidence is stale" in text and "--delta" in text, text
    out = reviewed.review(delta=True)
    assert out.exit == 0 and out.data["outcome"] == "passed", out.reason
    sent = reviewed.sent()
    assert "+line_0 = 100" in sent and "-line_0 = 0" in sent
    assert "theirs" not in sent and "mine" not in sent, "only what made the review stale"
    assert reviewed.used() == 1, "a round about main's changes alone is not counted"
    code, text = reviewed.merge()
    assert code == 0, text


def test_what_main_changed_can_fail_the_gate(reviewed):
    reviewed.main_changes("line_0 = None  # BREAKS\n")
    reviewed.review(delta=True)
    assert reviewed.outcome() == "failed" and reviewed.used() == 1
    assert reviewed.merge()[0] == 3
    reviewed.sent()
    out = reviewed.review(delta=True)
    assert "nothing changed" in out.reason and not reviewed.sent(), "main's change is reviewed once"
    assert reviewed.outcome() == "failed"


def test_a_delta_with_a_change_of_the_items_own_counts_as_before(reviewed):
    reviewed.main_changes("line_0 = 100\n")
    with (reviewed.tree / "a.py").open("a") as file:
        file.write("more = 1\n")
    git(reviewed.tree, "commit", "-qam", "one more line of the item")
    out = reviewed.review(delta=True)
    assert out.exit == 3 and "1 review rounds" in out.reason and not reviewed.sent()


def test_a_sync_that_leaves_the_items_files_alone_needs_no_review(reviewed):
    (reviewed.repo / "theirs.py").write_text("theirs = 1\n")
    git(reviewed.repo, "add", "theirs.py")
    git(reviewed.repo, "commit", "-qm", "main changes another file")
    git(reviewed.tree, "merge", "-q", "--no-edit", git(reviewed.repo, "rev-parse", "HEAD"))
    out = reviewed.review(delta=True)
    assert "nothing changed" in out.reason and not reviewed.sent()
    assert reviewed.merge()[0] == 0


def test_each_sync_is_reviewed_and_the_reviewer_is_told_whose_change_it_is(reviewed):
    for value in ("100", "200"):
        reviewed.main_changes(f"line_0 = {value}\n")
        assert reviewed.review(delta=True).exit == 0
        prompt = reviewed._seen.read_text()
        assert "came in from the base branch" in prompt
        assert f"+line_0 = {value}" in reviewed.sent() and reviewed.used() == 1
    assert reviewed.merge()[0] == 0


def test_a_chunk_of_such_a_round_can_be_run_again(reviewed):
    reviewed.main_changes("line_0 = 100\n")
    reviewed.review(delta=True)
    reviewed.sent()
    for _ in range(2):  # the record of the re-run is still one of main's change
        out = reviewed.review(chunks=[1])
        assert "nothing changed" not in out.reason, out.reason
        assert "came in from the base branch" in reviewed._seen.read_text()
        assert "+line_0 = 100" in reviewed.sent() and reviewed.used() == 1


def test_a_change_of_the_items_own_after_such_a_round_is_shown_alone_and_counts(reviewed):
    config = reviewed.repo / ".ddflow" / "config.toml"
    config.write_text(config.read_text().replace("max_rounds = 1", "max_rounds = 2"))
    reviewed.main_changes("line_0 = 100\n")
    assert reviewed.review(delta=True).exit == 0
    assert "+line_0 = 100" in reviewed.sent() and reviewed.used() == 1
    assert _item(reviewed.repo).gates["critic"].evidence["base_round"] == ["a.py"]
    reviewed.main_changes("line_0 = 200\n")
    with (reviewed.tree / "a.py").open("a") as file:
        file.write("more = 1\n")
    git(reviewed.tree, "commit", "-qam", "one more line of the item")
    reviewed.sent()
    assert reviewed.review(delta=True).exit == 0
    sent = reviewed.sent()
    assert "+more = 1" in sent and "line_0 = 200" not in sent
    assert (
        reviewed.used() == 2 and "base_round" not in _item(reviewed.repo).gates["critic"].evidence
    )


def test_a_diff_git_cannot_produce_is_said_and_is_not_nothing_changed(reviewed, monkeypatch):
    reviewed.main_changes("line_0 = 100\n")
    real = delta.W.git

    def broken(where, *args, **kw):
        if args[0] == "diff" and ":(literal)a.py" in args:
            return real(where, "diff", "no-such-commit", "--")
        return real(where, *args, **kw)

    monkeypatch.setattr(delta.W, "git", broken)
    out = reviewed.review(delta=True)
    assert out.exit == 3 and "could not be produced" in out.reason, out.reason
    assert "nothing changed" not in out.reason and not reviewed.sent()


def test_without_the_items_tree_the_answer_says_what_it_cannot_tell(reviewed):
    reviewed.main_changes("line_0 = 100\n")
    reviewed.tree.rename(reviewed.tree.with_name("moved-away"))
    out = reviewed.review(delta=True)
    assert out.exit == 3 and "cannot be told" in out.reason and "--full" in out.reason, out.reason
    assert not reviewed.sent()
