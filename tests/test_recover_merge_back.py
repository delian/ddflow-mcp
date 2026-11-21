"""B909a5afe72: the resume-vs-restart ``merge_back`` verdict for a parked branch.

A branch that holds its own committed work AND is behind its base (main moves on, so the
branch is ``code_behind``) is only safe to resume when the current base merges back
cleanly. ``branchsync.merge_back`` is that answer, computed with the cheap dry-run
primitives (the two ``git merge-base --is-ancestor`` questions, then the ``git merge-tree``
conflict probe) and surfaced machine-readable on ``ddflow sync --check`` and the claim
resume path, so nothing resumes a branch that will conflict only at the ci/merge gate.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import run_cli

from ddflow.services import branchsync as BS


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _branch(repo: Path, name: str, path: str, text: str, *, base: str = "main") -> None:
    _git(repo, "checkout", "-q", "-b", name, base)
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", f"{name}: {path}")
    _git(repo, "checkout", "-q", "main")


def _main_edit(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", f"main: {path}")


def test_up_to_date_when_main_is_already_an_ancestor(repo: Path) -> None:
    (repo / "a.txt").write_text("x\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "a")
    _branch(repo, "ddflow/clean", "mine.txt", "mine\n")
    _git(repo, "checkout", "-q", "ddflow/clean")  # HEAD ON the branch, not on main
    # main is an ancestor of this branch's tip (main has not moved past it): nothing to fold.
    assert BS.merge_back(repo, repo, "main").verdict == "up_to_date"


def test_superseded_when_the_branchs_work_is_all_in_main(repo: Path) -> None:
    (repo / "a.txt").write_text("x\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "a")
    _branch(repo, "ddflow/super", "mine.txt", "mine\n")
    _git(repo, "merge", "--ff-only", "ddflow/super")  # main now holds the branch's work
    _main_edit(repo, "later.txt", "later\n")  # main moved past it
    _git(repo, "checkout", "-q", "ddflow/super")
    assert BS.merge_back(repo, repo, "main").verdict == "superseded"


def test_clean_when_main_merges_back_cleanly(repo: Path) -> None:
    (repo / "a.txt").write_text("x\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "a")
    _branch(repo, "ddflow/clean", "mine.txt", "mine\n")
    _main_edit(repo, "other.txt", "later\n")  # main moved in a file the branch never touched
    _git(repo, "checkout", "-q", "ddflow/clean")
    v = BS.merge_back(repo, repo, "main")
    assert v.verdict == "clean"
    assert v.method in (BS.PR.MERGE_TREE, BS.PR.SCRATCH)


def test_conflicts_n_when_main_rewrote_a_file_the_branch_touched(repo: Path) -> None:
    (repo / "shared.txt").write_text("one\n")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-qm", "shared")
    _branch(repo, "ddflow/clash", "shared.txt", "branch\n")
    _main_edit(repo, "shared.txt", "main\n")
    _git(repo, "checkout", "-q", "ddflow/clash")
    v = BS.merge_back(repo, repo, "main")
    assert v.verdict == "conflicts:1"


def test_a_probe_that_could_not_run_is_unavailable_never_clean(repo: Path) -> None:
    (repo / "a.txt").write_text("x\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "a")
    _main_edit(repo, "b.txt", "b\n")
    # A base that does not resolve: `merge-base --is-ancestor` cannot answer, so the verdict
    # is unavailable -- never a wrong "clean".
    assert BS.merge_back(repo, repo, "no-such-base", head="HEAD").verdict == "unavailable"


def test_sync_check_reports_merge_back_for_a_code_behind_branch(repo: Path) -> None:
    """`ddflow sync --check` is machine-readable: a branch behind its base in code names the
    verdict up front (clean) instead of only failing later at merge time."""
    from ddflow.api.lifecycle.sync import sync

    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "src/")
    from ddflow.api import lifecycle as LC

    out = LC.claim(repo, "T1", agent="agent-mergeback")
    assert out.ok, out.reason
    wt = Path(out.data["worktree"])
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "mine.py").write_text("x = 1\n")
    _git(wt, "add", "src/mine.py")
    _git(wt, "commit", "-qm", "mine")
    _main_edit(repo, "src/main_only.py", "later\n")  # main now ahead of the branch

    got = sync(repo, item="T1", check=True, agent="agent-mergeback")
    assert got.data["status"] == "behind"
    assert got.data["code_behind"] > 0
    assert got.data["merge_back"] == "clean"


def test_sync_check_reports_up_to_date_for_an_already_current_branch(repo: Path) -> None:
    """`up_to_date` is the already-current answer, not the "never computed" empty sentinel:
    `sync --check` of a branch main has not moved past names the verdict too."""
    from ddflow.api.lifecycle.sync import sync

    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "src/")
    from ddflow.api import lifecycle as LC

    out = LC.claim(repo, "T1", agent="agent-mergeback")
    assert out.ok, out.reason
    got = sync(repo, item="T1", check=True, agent="agent-mergeback")
    assert got.data["status"] == "current"
    assert got.data["merge_back"] == "up_to_date"


def test_claim_resume_reports_merge_back_on_a_rebound_tree(repo: Path) -> None:
    """The resume/claim path is the verdict's other surface: re-claiming an item whose tree
    was recorded (a resume, not a fresh branch) names the verdict in the claim answer."""
    from ddflow.api import lifecycle as LC

    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "src/")
    out = LC.claim(repo, "T1", agent="agent-mergeback")
    assert out.ok, out.reason
    wt = Path(out.data["worktree"])
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "shared.py").write_text("branch\n")
    _git(wt, "add", "src/shared.py")
    _git(wt, "commit", "-qm", "branch shared")
    _main_edit(repo, "src/shared.py", "main\n")  # SAME path the branch committed: fold conflicts
    run_cli(repo, "release", "T1", "--note", "resume test released")
    rebind = LC.claim(repo, "T1", agent="agent-mergeback")
    assert rebind.ok, rebind.reason
    assert rebind.data.get("merge_back") == "conflicts:1"


def test_sync_check_distinguishes_clean_from_conflict(repo: Path) -> None:
    """The verdict is an ANSWER: the same branch shape devolves to ``conflicts:1`` the moment
    main rewrote a file the branch also touched."""
    from ddflow.api.lifecycle.sync import sync

    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "src/")
    from ddflow.api import lifecycle as LC

    out = LC.claim(repo, "T1", agent="agent-mergeback")
    assert out.ok, out.reason
    wt = Path(out.data["worktree"])
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "shared.py").write_text("branch\n")
    _git(wt, "add", "src/shared.py")
    _git(wt, "commit", "-qm", "branch shared")
    _main_edit(repo, "src/shared.py", "main\n")  # SAME file, different text

    got = sync(repo, item="T1", check=True, agent="agent-mergeback")
    assert got.data["status"] == "behind"
    assert got.data["code_behind"] > 0
    assert got.data["merge_back"] == "conflicts:1"


def _parked_branch(repo: Path, path: str) -> None:
    """T1 released with a committed branch (an orphan worktree), and main moved past it."""
    from ddflow.api import lifecycle as LC

    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "src/")
    out = LC.claim(repo, "T1", agent="agent-mergeback")
    assert out.ok, out.reason
    wt = Path(out.data["worktree"])
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "shared.py").write_text("branch\n")
    _git(wt, "add", "src/shared.py")
    _git(wt, "commit", "-qm", "branch shared")
    _main_edit(repo, path, "main\n")
    LC.release(repo, "T1", note="parked")


def _recover_row(repo: Path) -> dict:
    import json

    code, out, _ = run_cli(repo, "--json", "recover", "--all")
    assert code == 0, out
    (row,) = [r for r in json.loads(out) if r["item"] == "T1"]
    return row


def test_recover_row_names_conflicts_for_a_parked_branch(repo: Path) -> None:
    """`ddflow recover` is where the resume-vs-restart call is made: its row carries the
    verdict (machine-readable) and says it in the advice, not only after a claim."""
    _parked_branch(repo, "src/shared.py")  # main rewrote the file the branch committed
    row = _recover_row(repo)
    assert row["merge_back"] == "conflicts:1"
    assert "merge-back conflicts:1" in row["advice"]


def test_recover_row_names_clean_for_a_parked_branch(repo: Path) -> None:
    _parked_branch(repo, "src/other.py")
    row = _recover_row(repo)
    assert row["merge_back"] == "clean"
    assert "merge-back clean" in row["advice"]
