"""DX-sync-command: `ddflow sync` merges the recorded base into the item's branch when safe."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import run_cli

from ddflow.api import lifecycle as A
from ddflow.api.lifecycle.sync import sync
from ddflow.infra import worktree as W

ME = "agent-sync"


def _git(cwd, *a):
    return subprocess.run(
        ["git", "-C", str(cwd), *a], capture_output=True, text=True, check=True
    ).stdout.strip()


def _land(repo: Path, name: str, text: str = "x\n") -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", f"main: {name}")


def _claimed(repo: Path, globs: str = "src/"):
    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", globs)
    out = A.claim(repo, "T1", agent=ME)
    assert out.ok, out.reason
    return W.load_path(repo, _items(repo)["T1"].worktree)


def _items(repo):
    from helpers import items_of

    return items_of(repo)


def test_up_to_date_is_nothing_to_do(repo):
    _claimed(repo)
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "current" and not out.ok


def test_check_measures_and_counts_commits_touching_the_globs(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    _land(repo, "docs/b.md")
    head = _git(wt, "rev-parse", "HEAD")
    out = sync(repo, item="T1", check=True, agent=ME)
    assert out.data["status"] == "behind" and out.data["behind"] == 2
    assert out.data["touching_globs"] == 1
    assert _git(wt, "rev-parse", "HEAD") == head


def test_sync_merges_the_base_and_reports_gate_validity(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    out = sync(repo, item="T1", agent=ME)
    assert out.ok, out.reason
    assert out.data["status"] == "merged" and (wt / "src" / "a.py").exists()
    assert "gates_valid" in out.data and "gates_stale" in out.data


def test_sync_reports_ci_refresh_before_unit_tests(repo, monkeypatch):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.delenv("DDFLOW_AGENT_FAMILY", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("DDFLOW_GATES_TASK_PIPELINE", '["ci", "unit_tests", "merge"]')
    wt = _claimed(repo)
    _land(wt, "src/mine.py")
    code, stdout, stderr = run_cli(
        wt, "gate", "record", "T1", "ci", "--outcome", "passed", "--evidence", "suite"
    )
    assert code == 0, stdout + stderr
    ci = _items(repo)["T1"].gates["ci"]
    assert ci.evidence["tree_sha"] == _git(wt, "rev-parse", "--short=12", "HEAD") + "+clean"

    _land(repo, "docs/elsewhere.md")
    out = sync(repo, item="T1", agent=ME)

    assert out.ok and out.data["status"] == "merged", out.data
    assert "ci" in out.data["gates_valid"], out.data
    assert "Run `ddflow gate run T1 ci` before `unit_tests`" in out.data["text"]

    code, stdout, stderr = run_cli(
        wt, "gate", "record", "T1", "ci", "--outcome", "passed", "--evidence", "refreshed suite"
    )
    assert code == 0, stdout + stderr
    refreshed = _items(repo)["T1"].gates["ci"]
    assert refreshed.evidence["tree_sha"] == _git(wt, "rev-parse", "--short=12", "HEAD") + "+clean"
    current = sync(repo, item="T1", agent=ME)
    assert current.data["status"] == "current"
    assert "before `unit_tests`" not in (current.data.get("text") or current.reason)


def test_uncommitted_changes_refuse_the_sync(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("dirty\n")
    head = _git(wt, "rev-parse", "HEAD")
    out = sync(repo, item="T1", agent=ME)
    assert out.exit != 0 and out.data["status"] == "refused" and "README.md" in out.data["dirty"]
    assert _git(wt, "rev-parse", "HEAD") == head


def test_a_conflict_aborts_the_merge_and_names_the_files(repo):
    wt = _claimed(repo)
    _land(repo, "src/c.py", "main\n")
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "c.py").write_text("branch\n")
    _git(wt, "add", "src/c.py")
    _git(wt, "commit", "-qm", "branch c")
    head = _git(wt, "rev-parse", "HEAD")
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "conflict" and "src/c.py" in out.data["conflicts"]
    assert _git(wt, "rev-parse", "HEAD") == head
    assert _git(wt, "status", "--porcelain") == ""
    assert (
        subprocess.run(
            ["git", "-C", str(wt), "rev-parse", "-q", "--verify", "MERGE_HEAD"], capture_output=True
        ).returncode
        != 0
    )


def test_the_command_is_declared_and_runs_from_the_cli(repo):
    _claimed(repo)
    code, out, err = run_cli(repo, "sync", "T1", "--check")
    assert code == 2, err
    assert "up to date" in (out + err)


def test_an_untracked_file_the_base_adds_is_a_refusal_not_a_conflict(repo):
    wt = _claimed(repo)
    _land(repo, "src/new.py", "base\n")
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "new.py").write_text("mine\n")
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "refused" and not out.data["conflicts"]
    assert (wt / "src" / "new.py").read_text() == "mine\n"


def test_without_an_item_it_syncs_the_worktree_the_caller_stands_in(repo, monkeypatch):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    monkeypatch.chdir(wt)
    out = sync(repo, agent=ME)
    assert out.ok and out.data["item"] == "T1" and (wt / "src" / "a.py").exists()


def test_a_base_that_cannot_be_measured_is_could_not_tell_not_a_failure(repo, monkeypatch):
    from ddflow.services import drift

    _claimed(repo)
    monkeypatch.setattr(
        drift, "measure", lambda *a, **k: drift.DriftReport("main", None, detail="no such ref")
    )
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "unknown" and out.exit == 2


def test_the_help_index_files_sync_under_its_declared_group_not_unmapped():
    from ddflow.services.help import render_index
    from ddflow.surfaces import tools

    text = render_index(tools=tools.TOOLS)
    assert "ddflow_sync" in text and "Unmapped" not in text


def test_a_gate_that_was_never_green_is_not_reported_as_still_valid(repo):
    _claimed(repo)
    run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "research",
        "--outcome",
        "unavailable",
        "--reason",
        "no net",
        "--agent",
        ME,
    )
    run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "rules",
        "--outcome",
        "passed",
        "--evidence",
        "read",
        "--agent",
        ME,
    )
    _land(repo, "src/a.py")
    out = sync(repo, item="T1", agent=ME)
    assert out.ok, out.reason
    assert "research" not in out.data["gates_valid"]
    assert "research" in out.data["gates_not_passing"]


def test_gate_status_marks_a_gate_sync_reported_stale(repo):
    """B1aec051374: after `sync` reports a recorded review stale (main touched its globs),
    `gate status` must show a STALE marker, not a bare [x], so a reader can tell which
    reviews no longer cover the branch."""
    wt = _claimed(repo)
    run_cli(
        wt,
        "gate",
        "record",
        "T1",
        "standards",
        "--outcome",
        "passed",
        "--evidence",
        "ran",
        "--model",
        "gemini-2.5-pro",
        "--agent",
        ME,
    )
    _land(repo, "src/other.py")
    out = sync(repo, item="T1", agent=ME)
    assert out.ok, out.reason
    assert "standards" in out.data["gates_stale"], out.data
    code, stdout, stderr = run_cli(repo, "gate", "status", "T1")
    assert code == 0, stderr
    assert "STALE" in (stdout + stderr), stdout + stderr


def test_a_pin_naming_a_directory_is_touched_by_a_path_under_it():
    from ddflow.services.branchsync import _inside_dir

    assert _inside_dir("tests/golden/__snapshots__/", {"tests/golden/__snapshots__/a.ambr"})
    assert not _inside_dir("tests/golden/__snapshots__/", {"tests/golden/b.py"})
    assert not _inside_dir("README.md", {"README.md"})


def test_a_failed_abort_is_not_reported_as_an_untouched_branch(repo, monkeypatch):
    from ddflow.services import branchsync

    wt = _claimed(repo)
    _land(repo, "src/c.py", "main\n")
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "c.py").write_text("branch\n")
    _git(wt, "add", "src/c.py")
    _git(wt, "commit", "-qm", "branch c")
    real = branchsync.W.git

    def git(tree, *a, **k):
        if a[:2] == ("merge", "--abort"):
            return branchsync.G.GitResult(1, "", "index.lock exists")
        return real(tree, *a, **k)

    monkeypatch.setattr(branchsync.W, "git", git)
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "conflict" and "ABORT FAILED" in out.reason


def test_a_sync_of_unrelated_main_work_leaves_the_judged_gates_valid(repo):
    """B-sync-main-makes-gates-stale-without-touching-globs: gates an agent judged about the
    item's own change (standards, critic) are compared by the item's changed paths, not the
    whole tree, so main work in files the item never touched does not make them stale."""
    wt = _claimed(repo)
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "mine.py").write_text("x = 1\n")
    _git(wt, "add", "src/mine.py")
    _git(wt, "commit", "-qm", "mine")
    for gate in ("standards", "critic"):
        r = run_cli(
            wt, "gate", "record", "T1", gate, "--outcome", "passed", "--evidence", "ran",
            "--model", "gemini-2.5-pro",
        )  # fmt: skip
        assert r[0] == 0, r
    _land(repo, "docs/elsewhere.md")
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "merged", out.reason
    assert {"standards", "critic"} <= set(out.data["gates_valid"]), out.data
    assert not {"standards", "critic"} & set(out.data["gates_stale"]), out.data


def test_a_test_added_after_the_gate_does_not_make_it_stale_at_sync(repo):
    """The same `[review].triage_ignore_globs` as triage: a regression test added after a
    judged gate passed is not a difference."""
    wt = _claimed(repo)
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "mine.py").write_text("x = 1\n")
    _git(wt, "add", "src/mine.py")
    _git(wt, "commit", "-qm", "mine")
    r = run_cli(
        wt, "gate", "record", "T1", "standards", "--outcome", "passed", "--evidence", "ran",
        "--model", "gemini-2.5-pro",
    )  # fmt: skip
    assert r[0] == 0, r
    (wt / "tests").mkdir(exist_ok=True)
    (wt / "tests" / "test_mine.py").write_text("def test_x():\n    pass\n")
    _git(wt, "add", "tests/test_mine.py")
    _git(wt, "commit", "-qm", "a test")
    _land(repo, "docs/elsewhere.md")
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "merged", out.reason
    assert "standards" in out.data["gates_valid"], out.data
