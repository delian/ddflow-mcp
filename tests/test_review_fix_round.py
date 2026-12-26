"""A review round that only re-checks fixes (bug Be1818cd552): findings whose cited lines
a later commit rewrote are marked superseded, not re-raised, and such a round is free."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

import ddflow.api.review as api
from ddflow.api import review_supersede as SS
from ddflow.core.model import fold
from ddflow.infra.log import EventLog


def _setup(repo: Path, tmp_path: Path, extra: str = "") -> Path:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    cli = tmp_path / "fake-reviewer"
    cli.write_text(
        "#!/bin/sh\nin=$(cat)\n"
        f'printf "%s" "$in" > "{prompts}/$$.txt"\n'
        'case "$in" in *"+x = 1  # FINDME"*) printf \'FINDING HIGH x.py:1\\nbad line\\n\\n'
        "STATUS: FINDINGS 1\\n';; *) echo 'STATUS: NO FINDINGS';; esac\n"
    )
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        "[worktree]\nenabled = false\n"
        + extra
        + f'[[reviewer]]\nname = "fake"\nkind = "command"\ncommand = "{cli}"\n'
        'model = "gemini-2.5-pro"\ngates = ["critic", "rubber_duck"]\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    (repo / "x.py").write_text("x = 1  # FINDME\ny = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")
    return prompts


def _review(repo: Path, **kw):
    return api.review(repo, gate="critic", item="T1", branch="feat", **kw)


def _commit(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", "c")


def _prompts_of(prompts: Path, call) -> str:
    before = set(prompts.iterdir())
    call()
    return "\n".join(p.read_text() for p in sorted(set(prompts.iterdir()) - before))


def _ev(repo: Path) -> dict:
    return fold(EventLog(repo).read_all(), strict=False).items["T1"].gates["critic"].evidence


def test_old_side_ranges_and_locations():
    diff = "--- a/x.py\n+++ b/x.py\n@@ -2,4 +2,3 @@\n k\n-a\n-b\n+c\n z\n"
    ch = SS.changed_old_lines(diff)
    assert ch == {"x.py": [(3, 3), (4, 4)]}
    assert SS.is_superseded("x.py:4", ch) and not SS.is_superseded("x.py:2", ch)
    assert not SS.is_superseded("x.py:5", ch)
    added = "--- /dev/null\n+++ b/n.py\n@@ -0,0 +1,1 @@\n+q\n"
    assert SS.changed_old_lines(diff + added) == ch
    assert not SS.is_superseded("x.py", ch) and not SS.is_superseded("y.py:3", ch)


def test_a_finding_on_rewritten_lines_is_superseded_not_reraised(repo, tmp_path):
    prompts = _setup(repo, tmp_path)
    _review(repo)
    _commit(repo, "x.py", "x = 2\ny = 2\n")
    text = _prompts_of(prompts, lambda: _review(repo))
    assert "SUPERSEDED" in text
    assert "triage: untriaged" not in text
    ev = _ev(repo)
    assert ev["superseded"] and ev["fix_round"] is True


def test_a_finding_on_untouched_lines_is_still_reraised(repo, tmp_path):
    prompts = _setup(repo, tmp_path)
    _review(repo)
    _commit(repo, "x.py", "x = 1  # FINDME\ny = 3\n")  # line 2 only
    text = _prompts_of(prompts, lambda: _review(repo, full=True))
    assert "SUPERSEDED" not in text and "triage: untriaged" in text
    assert "superseded" not in _ev(repo)


def test_a_fix_round_does_not_spend_the_budget(repo, tmp_path):
    _setup(repo, tmp_path, "[review]\nmax_rounds = 1\n")
    _review(repo)
    _commit(repo, "x.py", "x = 2\ny = 2\n")
    out = _review(repo)
    assert out.exit == 0, out.reason
    assert _ev(repo)["fix_round"] is True
    # still one full round used, so a plain full re-review stays refused
    _commit(repo, "z.py", "z = 1\n")
    assert _review(repo).exit == 3


def test_automatic_delta_can_recheck_a_free_fix_past_the_cap(repo, tmp_path):
    _setup(repo, tmp_path, "[review]\nmax_rounds = 1\ndelta_default = true\n")
    assert _review(repo).data["outcome"] == "failed"
    _commit(repo, "x.py", "x = 2\ny = 2\n")

    assert _review(repo, full=True).exit == 3
    out = _review(repo)
    assert out.exit == 0, out.reason
    assert _ev(repo)["fix_round"] is True
    assert "rounds used 1/1" in out.data["text"]

    _commit(repo, "z.py", "z = 1\n")
    assert _review(repo).exit == 3


def test_extensionless_files_and_dash_content_lines():
    diff = (
        "--- a/Makefile\n+++ b/Makefile\n@@ -9,3 +9,3 @@\n k\n-all:\n+all2:\n z\n"
        "--- a/p.py\n+++ b/p.py\n@@ -1,3 +1,3 @@\n a\n--- old\n+++ new\n b\n"
    )
    ch = SS.changed_old_lines(diff)
    assert SS.is_superseded("Makefile:10", ch) and not SS.is_superseded("Makefile:9", ch)
    assert SS.is_superseded("p.py:2", ch)
    assert SS.is_superseded("see Makefile:10", ch) and SS.is_superseded("in p.py:2", ch)
    assert not SS.is_superseded("footer() in Makefile", ch)
    twin = "--- a/a/pkg/__init__.py\n+++ b/a/pkg/__init__.py\n@@ -5,1 +5,1 @@\n-a\n+b\n"
    twin += "--- a/pkg/__init__.py\n+++ b/pkg/__init__.py\n@@ -1,1 +1,1 @@\n-a\n+b\n"
    assert SS.is_superseded("pkg/__init__.py:1", SS.changed_old_lines(twin))


def test_re_review_prompt_asks_for_each_prior_finding_to_be_checked(repo, tmp_path):
    prompts = _setup(repo, tmp_path)
    _review(repo)
    _commit(repo, "x.py", "x = 1  # FINDME\ny = 3\n")
    text = _prompts_of(prompts, lambda: _review(repo, full=True))
    assert "check each previous finding against the current code" in text
    assert "do not carry it over" in text and "still stands" in text


def test_review_says_a_foreground_run_can_be_cut_and_to_use_detach(repo, tmp_path):
    _setup(repo, tmp_path)
    lines: list[str] = []
    api.review(repo, gate="critic", item="T1", branch="feat", on_progress=lines.append)
    assert any("detach" in ln for ln in lines)
    assert any("background" in ln for ln in lines)


def test_explicit_delta_recheck_of_a_free_fix_past_the_cap_is_free(repo, tmp_path):
    """Bug B09a1deb368: `--delta` over a commit that fixed every finding is the same fix round
    and costs no round, no `--force` and no operator approval."""
    _setup(repo, tmp_path, "[review]\nmax_rounds = 1\n")
    assert _review(repo).data["outcome"] == "failed"
    _commit(repo, "x.py", "x = 2\ny = 2\n")
    out = _review(repo, delta=True)
    assert out.exit == 0, out.reason
    assert _ev(repo)["fix_round"] is True
    # a delta that fixed nothing is still a counted round: refused past the cap
    _commit(repo, "z.py", "z = 1\n")
    assert _review(repo, delta=True).exit == 3


def test_a_fix_round_says_that_it_cannot_show_a_finding_it_did_not_rewrite(repo, tmp_path):
    """Bug Bdc2290216a: the free fix round is a delta too. A confirmed finding whose lines it
    does not show is listed, so the reviewer must be told that these commits cannot settle it."""
    prompts = _setup(repo, tmp_path)
    cli = tmp_path / "fake-reviewer"
    cli.write_text(
        cli.read_text().replace(
            "bad line\\n\\nSTATUS: FINDINGS 1",
            "bad line\\n\\nFINDING HIGH y.py:1\\nother line\\n\\nSTATUS: FINDINGS 2",
        )
    )
    _commit(repo, "y.py", "z = 1\n")
    _review(repo)
    for n, probe in (("1", "x.py:1 is rewritten"), ("2", "y.py:1 is guarded in x.py")):
        code, _out, err = run_cli(
            repo, "review", "triage", "T1", "--gate", "critic", "--finding", n,
            "--confirmed", "--probe", probe,
        )  # fmt: skip
        assert code == 0, err
    _commit(repo, "x.py", "x = 2\ny = 2\n")
    text = _prompts_of(prompts, lambda: _review(repo))
    assert _ev(repo)["fix_round"] is True
    assert "SUPERSEDED" in text and "triage: confirmed -- probe: y.py:1" in text
    assert "+z = 1" not in text
    assert "cannot be re-checked from them" in text


def test_a_fix_round_that_rewrote_every_finding_needs_no_such_caveat(repo, tmp_path):
    prompts = _setup(repo, tmp_path)
    _review(repo)
    _commit(repo, "x.py", "x = 2\ny = 2\n")
    text = _prompts_of(prompts, lambda: _review(repo))
    assert _ev(repo)["fix_round"] is True and "SUPERSEDED" in text
    assert "cannot be re-checked from them" not in text
