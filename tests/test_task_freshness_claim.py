"""Task freshness at claim (RR-freshness): a task that has drifted says so, a blocked one is
refused until it is settled, forcing the claim goes past it, and each settlement (REVISED, CONFIRMED)
clears it."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.services import approval as APV

#: A commit date no filing time can reach: the commit is AFTER the task however fast the test runs.
LATER = "2099-01-01T00:00:00+0000"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *APV.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def _git(root: Path, *args: str, date: str = "") -> str:
    env = {**os.environ, **({"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date} if date else {})}
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _land(repo: Path, rel: str, text: str = "x\n", date: str = LATER) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text)
    _git(repo, "add", rel)
    _git(repo, "commit", "-qm", f"base touches {rel}", date=date)


def _filed(
    repo: Path, body: str = "describes mine/a.py", globs: str = "mine/*.py", **knobs
) -> None:
    run_cli(repo, "init")
    if knobs:
        cfg = repo / ".ddflow" / "config.toml"
        cfg.write_text("[freshness]\n" + "".join(f"{k} = {v}\n" for k, v in knobs.items()))
    (repo / "mine").mkdir()
    (repo / "mine" / "a.py").write_text("a\n")
    (repo / ".gitignore").write_text(".ddflow/local/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    run_cli(repo, "phase", "add", "P", "--title", "phase")
    run_cli(
        repo,
        "task",
        "add",
        "T",
        "--phase",
        "P",
        "--title",
        "task",
        "--globs",
        globs,
        "--body",
        body,
    )


def _claim(repo, *extra):
    return run_cli(repo, "claim", "T", *extra)


def test_a_task_that_did_not_drift_claims_silently(repo):
    _filed(repo)
    _land(repo, "elsewhere/x.py")  # not its files
    code, out, err = _claim(repo)
    assert code == 0 and "DRIFTED" not in out, (out, err)


def test_commits_touching_its_files_make_the_claim_say_the_task_drifted_and_still_succeed(repo):
    _filed(repo, warn_commits=2)
    _land(repo, "mine/b.py")
    code, out, _ = _claim(repo)
    assert code == 0 and "DRIFTED" not in out  # one touch is under warn_commits 2
    run_cli(repo, "release", "T")
    _land(repo, "mine/c.py")
    code, out, err = _claim(repo)
    assert code == 0, (out, err)
    assert "NOTE: T has DRIFTED since it was filed: 2 commits on main touched your files" in out
    assert "mine/b.py" in out and "REVISED" in out and "OBSOLETE" in out and "CONFIRMED" in out


def test_block_commits_refuses_until_settled_and_forcing_the_claim_goes_past(repo):
    _filed(repo, warn_commits=1, block_commits=2)
    _land(repo, "mine/b.py")
    _land(repo, "mine/c.py")
    code, out, err = _claim(repo)
    assert code == 3 and "refusing to claim T" in out + err and "DRIFTED" in out + err, (out, err)
    code, out, err = _claim(repo, "--force")
    assert code == 0 and out.startswith("claimed T"), (out, err)  # forcing the claim goes past it


def test_confirmed_is_a_fresh_tag_and_it_clears_the_task_until_the_base_moves_again(repo):
    _filed(repo, warn_commits=1, block_commits=2)
    _land(repo, "mine/b.py")
    _land(repo, "mine/c.py")
    tip = _git(repo, "rev-parse", "HEAD")
    assert _claim(repo)[0] == 3
    run_cli(repo, "update", "T", "--add-tags", f"fresh:{tip}")  # CONFIRMED: read the new code
    code, out, err = _claim(repo)
    assert code == 0 and "DRIFTED" not in out, (out, err)
    run_cli(repo, "release", "T")
    _land(repo, "mine/d.py")  # one more after the stamp: under block 2, over warn 1
    code, out, _ = _claim(repo)
    assert code == 0 and "1 commit on main touched" in out and "last reviewed" in out


def test_revised_is_a_body_edit_and_commits_before_it_no_longer_count(repo):
    """Real commit times here (no future dates): filed, a base commit a second later, the body
    edited a second after that; the commit predates the edit, so the task is fresh again."""
    _filed(repo, warn_commits=1)
    time.sleep(1.2)
    _land(repo, "mine/b.py", date="")
    code, out, _ = _claim(repo)
    assert code == 0 and "DRIFTED" in out
    run_cli(repo, "release", "T")
    time.sleep(1.2)
    run_cli(repo, "update", "T", "--body", "rewritten against the new code")  # REVISED
    code, out, _ = _claim(repo)
    assert code == 0 and "DRIFTED" not in out


def test_a_decision_governing_its_files_added_since_makes_it_drifted(repo):
    _filed(repo, warn_commits=9)
    run_cli(repo, "decision", "add", "--id", "D-mine", "--title", "mine rules", "--decision", "do it this way",
            "--globs", "mine/*.py")  # fmt: skip
    code, out, err = _claim(repo)
    assert code == 0 and "decisions changed: D-mine (added)" in out, (out, err)


def test_a_named_file_deleted_on_the_base_and_a_finished_item_the_body_names_are_listed(repo):
    _filed(repo, body="builds on DX-first", globs="mine/a.py", warn_commits=9)
    run_cli(
        repo, "task", "add", "DX-first", "--phase", "P", "--title", "first", "--globs", "other.py"
    )
    _git(repo, "rm", "-q", "mine/a.py")
    _git(repo, "commit", "-qm", "delete a", date=LATER)
    from ddflow.infra.log import EventLog

    EventLog(repo, "x").append("item.completed", "DX-first", {"kind": "task"})
    code, out, err = _claim(repo)
    assert code == 0, (out, err)
    assert (
        "moved or deleted: mine/a.py -> deleted" in out
        and "finished since it was written: DX-first" in out
    )


def test_both_knobs_at_zero_turn_the_check_off(repo):
    _filed(repo, warn_commits=0, block_commits=0)
    _land(repo, "mine/b.py")
    code, out, _ = _claim(repo)
    assert code == 0 and "DRIFTED" not in out


def test_the_knobs_are_declared_and_refuse_a_negative_count(tmp_path):
    from ddflow.config import Config
    from ddflow.config_sections._docs import DECLARED

    cfg = Config.load(tmp_path)
    assert (cfg.freshness.warn_commits, cfg.freshness.block_commits) == (5, 0)
    assert DECLARED["freshness.warn_commits"].check(-1) and not DECLARED[
        "freshness.warn_commits"
    ].check(0)


def test_a_stamp_tag_with_no_review_event_still_sees_a_decision_made_after_the_stamps_day(repo):
    """Review finding: an imported item carrying only `fresh:<sha>` lost the decisions component."""
    _filed(repo, warn_commits=9)
    sha = _git(repo, "rev-parse", "HEAD")
    from ddflow.infra.log import EventLog

    EventLog(repo, "x").append("task.added", "U", {"title": "imported", "tags": [f"fresh:{sha}"],
                                                    "globs": ["mine/*.py"], "parent": "P"})  # fmt: skip
    run_cli(
        repo,
        "decision",
        "add",
        "--id",
        "D-late",
        "--title",
        "late",
        "--decision",
        "x",
        "--globs",
        "mine/*.py",
    )
    _code, out, err = run_cli(repo, "claim", "U")
    assert "decisions changed: D-late (added)" in out and "since it was stamped" in out, (out, err)
