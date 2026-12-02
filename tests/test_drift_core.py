"""services/drift.py: the one drift calculation (D-drift-measure, D-item-base-branch)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.core.records import Decision
from ddflow.infra.log import EventLog
from ddflow.services import drift as D


def _git(cwd: Path, *a: str) -> str:
    r = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *a],
        capture_output=True,
        text=True,
        check=True,
    )
    return r.stdout.strip()


def _commit(cwd: Path, name: str, text: str = "x\n", msg: str = "") -> str:
    p = cwd / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "-q", "-m", msg or f"touch {name}")
    return _git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / ".git" / "info" / "exclude").write_text(".ddflow/\n")
    _commit(r, "README.md", "hi\n", "root")
    return r


def _tree(repo: Path, name: str, base: str, item: str) -> Path:
    wt = repo.parent / name
    _git(repo, "worktree", "add", "-q", "-b", name, str(wt), base)
    EventLog(repo, "agent-test").append(
        "worktree.created", item, {"path": str(wt), "branch": name, "base": base}
    )
    return wt


def test_gitflow_main_far_ahead_of_develop_is_not_drift_for_a_develop_item(repo):
    """The item's recorded base is `develop`; `main` racing ahead is not its drift."""
    _git(repo, "branch", "develop")
    wt = _tree(repo, "feat", "develop", "T1")
    for i in range(5):
        _commit(repo, f"m{i}.txt")
    assert D.base_of(repo, wt) == "develop"
    r = D.measure(repo, wt)
    assert (r.base, r.behind) == ("develop", 0)
    _git(repo, "checkout", "-q", "develop")
    _commit(repo, "d.txt", "d\n", "develop moves")
    r = D.measure(repo, wt)
    assert r.behind == 1 and r.commits[0].subject == "develop moves"


def test_a_stacked_base_that_was_deleted_falls_back_to_the_default_branch(repo):
    wt = _tree(repo, "feat", "main", "T2")
    EventLog(repo, "agent-test").append(
        "worktree.created", "T2", {"path": str(wt), "branch": "feat", "base": "gone"}
    )
    assert D.base_of(repo, wt) == "main"


def test_relevant_and_unrelated_commits_are_told_apart(repo):
    wt = _tree(repo, "feat", "main", "T3")
    _commit(repo, "src/a.py")
    _commit(repo, "docs/b.md")
    r = D.measure(repo, wt, globs=["src/"], rulebooks=())
    assert r.behind == 2
    assert [c.paths for c in r.relevant] == [("src/a.py",)]
    assert [c.paths for c in r.unrelated] == [("docs/b.md",)]
    assert D.measure(repo, wt).relevant == ()


def test_since_never_lists_what_the_tree_already_carries(repo):
    first = _commit(repo, "a.txt")
    _commit(repo, "b.txt")
    wt = _tree(repo, "feat", "main", "T8")
    _commit(repo, "c.txt")
    r = D.measure(repo, wt, since=first)
    assert r.behind == 1 and [c.paths for c in r.commits] == [("c.txt",)]


def test_since_limits_the_commits_to_those_after_the_last_seen_sha(repo):
    wt = _tree(repo, "feat", "main", "T4")
    first = _commit(repo, "a.txt")
    _commit(repo, "b.txt")
    r = D.measure(repo, wt, since=first)
    assert r.behind == 2 and [c.paths for c in r.commits] == [("b.txt",)]


def test_unrelated_history_is_could_not_tell_never_zero(repo):
    wt = _tree(repo, "feat", "main", "T5")
    assert D.measure(repo, wt, "no-such-branch").behind is None


def test_renamed_and_deleted_paths_are_named(repo):
    _commit(repo, "old.py", "def f():\n    return 1\n" * 5)
    _commit(repo, "gone.py", "g\n" * 5)
    since = _git(repo, "rev-parse", "HEAD")
    _git(repo, "mv", "old.py", "new.py")
    _git(repo, "rm", "-q", "gone.py")
    _git(repo, "commit", "-q", "-m", "mv")
    got = D.moved_or_gone(repo, ["old.py", "gone.py", "README.md"], since)
    assert got == {"old.py": "new.py", "gone.py": None}


def test_decisions_added_or_superseded_after_a_time_that_govern_the_globs():
    ds = {
        "old": Decision("old", globs=["src/"], at="2026-01-01", superseded_by="new"),
        "new": Decision("new", globs=["src/"], at="2026-03-01"),
        "other": Decision("other", globs=["docs/"], at="2026-03-01"),
    }
    got = D.decisions_changed(SimpleNamespace(decisions=ds), ["src/a.py"], "2026-02-01")
    assert [(c.id, c.how) for c in got] == [("new", "added"), ("old", "superseded")]
    assert D.decisions_changed(SimpleNamespace(decisions=ds), ["src/a.py"], "2026-04-01") == []
    ds["old"].at = ""
    again = D.decisions_changed(SimpleNamespace(decisions=ds), ["src/a.py"], "2026-02-01")
    assert [(c.id, c.how) for c in again] == [("new", "added"), ("old", "superseded")]


def test_stamp_coverage_and_last_seen(repo):
    a = _commit(repo, "a.txt")
    b = _commit(repo, "b.txt")
    assert D.stamp(repo, "main") == b and D.stamp(repo, "nope") == ""
    assert D.is_covered(repo, [a], b) and D.uncovered(repo, [a, b], a) == [b]
    assert D.last_seen(repo, repo) == ""
    D.set_last_seen(repo, repo, b)
    assert D.last_seen(repo, repo) == b


def test_a_merge_commit_lists_the_paths_it_brought(repo):
    wt = _tree(repo, "feat", "main", "T6")
    _git(repo, "checkout", "-q", "-b", "side")
    _commit(repo, "src/s.py")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    r = D.measure(repo, wt, globs=["src/"])
    assert any(c.subject == "merge side" for c in r.relevant)
    assert len([c for c in r.commits if c.subject == "merge side"]) == 1


def test_moved_or_gone_is_none_when_git_cannot_say(repo):
    assert D.moved_or_gone(repo, ["README.md"], "0" * 40) is None


def test_a_merge_is_not_relevant_to_globs_only_the_mainline_touched(repo):
    wt = _tree(repo, "feat", "main", "T7")
    _git(repo, "checkout", "-q", "-b", "side")
    _commit(repo, "src/s.py")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "docs/d.md")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    r = D.measure(repo, wt, globs=["docs/"])
    merge = next(c for c in r.commits if c.subject == "merge side")
    assert merge.paths == ("src/s.py",) and merge not in r.relevant


def test_a_side_branch_sync_merge_does_not_echo_already_present_base_paths(repo):
    """B-drift-side-sync-echo: another item's sync merge merged into main must not count
    imported shared-base paths that HEAD already carries."""
    _git(repo, "checkout", "-q", "-b", "side")
    _commit(repo, "src/other.py")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/leased.py", "m1\n", "main leased")
    wt = _tree(repo, "feat", "main", "T9")

    _git(repo, "checkout", "-q", "side")
    _git(repo, "merge", "-q", "--no-ff", "-m", "sync main", "main")
    _commit(repo, "src/other2.py")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")

    r = D.measure(repo, wt, globs=["src/leased.py"])
    assert r.relevant == ()
    assert any("src/other2.py" in c.paths for c in r.commits)


def test_a_side_branch_sync_merge_preserves_conflict_resolution_paths(repo):
    """B-drift-side-sync-echo: if a side-branch sync merge actually resolved a conflict on
    a leased path (differing from both parents), that path remains relevant."""
    _commit(repo, "src/leased.py", "base\n", "base leased")
    _git(repo, "checkout", "-q", "-b", "side")
    _commit(repo, "src/leased.py", "side\n", "side leased")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/leased.py", "main\n", "main leased")
    wt = _tree(repo, "feat", "main", "T10")

    _git(repo, "checkout", "-q", "side")
    r_merge = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-commit", "main"],
        capture_output=True,
        text=True,
    )
    assert r_merge.returncode != 0
    (repo / "src/leased.py").write_text("merged\n")
    _git(repo, "add", "src/leased.py")
    _git(repo, "commit", "-q", "-m", "sync main with conflict resolution")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")

    r = D.measure(repo, wt, globs=["src/leased.py"])
    sync_commit = next(c for c in r.commits if c.subject == "sync main with conflict resolution")
    assert "src/leased.py" in sync_commit.paths
    assert sync_commit in r.relevant


def test_a_side_branch_sync_merge_of_newer_main_does_not_echo_older_shared_base_paths(repo):
    """B-drift-side-sync-echo: when side synced a newer main (M2) than HEAD (M1), the
    sync merge must not echo M1's path while still reporting M2's genuinely new path."""
    _git(repo, "checkout", "-q", "-b", "side")
    _commit(repo, "src/other.py")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/leased.py", "m1\n", "M1 leased")
    wt = _tree(repo, "feat", "main", "T11")
    _commit(repo, "docs/d.md", "m2\n", "M2 docs")

    _git(repo, "checkout", "-q", "side")
    _git(repo, "merge", "-q", "--no-ff", "-m", "sync M2", "main")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")

    r = D.measure(repo, wt, globs=["src/leased.py"])
    assert r.relevant == ()
    sync_commit = next(c for c in r.commits if c.subject == "sync M2")
    assert "src/leased.py" not in sync_commit.paths
    assert "docs/d.md" in sync_commit.paths


def test_a_competing_merge_resolving_to_second_parent_preserves_paths(repo):
    """Rubber-duck #2: if HEAD and main both merge the same P and Q, and main resolves a
    conflict by taking Q's version, main's merge still reports the conflicted path."""
    _commit(repo, "src/leased.py", "base\n", "base")
    _git(repo, "checkout", "-q", "-b", "q")
    _commit(repo, "src/leased.py", "from-q\n", "Q")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/leased.py", "from-p\n", "P")
    wt = _tree(repo, "feat", "main", "T12")

    r_wt = subprocess.run(
        ["git", "-C", str(wt), "merge", "--no-commit", "q"],
        capture_output=True,
        text=True,
    )
    assert r_wt.returncode != 0
    (wt / "src/leased.py").write_text("from-head\n")
    _git(wt, "add", "src/leased.py")
    _git(wt, "commit", "-q", "-m", "head merge")

    _git(repo, "merge", "-q", "-X", "theirs", "-m", "main merge taking Q", "q")

    r = D.measure(repo, wt, globs=["src/leased.py"])
    assert len(r.commits) == 1
    assert "src/leased.py" in r.commits[0].paths
    assert r.relevant == r.commits


def test_a_clean_duplicate_merge_of_same_parents_is_filtered(repo):
    """Delta review #3: if HEAD and main both cleanly merge the same P and Q, main's
    duplicate merge must not echo Q's paths that HEAD already carries."""
    _git(repo, "checkout", "-q", "-b", "q")
    _commit(repo, "src/leased.py", "from-q\n", "Q")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "docs/d.md", "from-p\n", "P")
    wt = _tree(repo, "feat", "main", "T13")

    _git(wt, "merge", "-q", "--no-ff", "-m", "head merge Q", "q")
    _commit(wt, "src/leased.py", "from-item\n", "item edits after merge")
    _git(repo, "merge", "-q", "--no-ff", "-m", "main merge Q", "q")

    r = D.measure(repo, wt, globs=["src/leased.py"])
    assert r.relevant == ()


def test_a_clean_duplicate_merge_with_both_parents_editing_same_file_is_filtered(repo):
    """Rubber-duck #5: if p1 and p2 both edit different lines of src/leased.py cleanly,
    and both HEAD and main merge p2 producing identical trees, main's duplicate merge
    must not echo src/leased.py."""
    _commit(repo, "src/leased.py", "line1\nline2\nline3\nline4\n", "base")
    _git(repo, "checkout", "-q", "-b", "q")
    _commit(repo, "src/leased.py", "line1\nline2\nline3\nline4-q\n", "Q edits line 4")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/leased.py", "line1-p\nline2\nline3\nline4\n", "P edits line 1")
    wt = _tree(repo, "feat", "main", "T14")

    _git(wt, "merge", "-q", "--no-ff", "-m", "head merge Q", "q")
    _git(repo, "merge", "-q", "--no-ff", "-m", "main merge Q", "q")

    r = D.measure(repo, wt, globs=["src/leased.py"])
    assert r.relevant == ()
