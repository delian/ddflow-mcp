"""The base-moved line and the task-freshness line on `ddflow brief` (DX-drift-notice-brief).

The notice itself is `tests/test_drift_notice.py` and the freshness measure is
`tests/test_task_freshness.py`; here only where they ride: the brief says each once the way the
heartbeat and the claim do, stays quiet when there is nothing to say, and obeys the same knobs.
"""

from __future__ import annotations

import os
import subprocess
import sys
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


def _git(root: Path, *args: str, date: str = "") -> None:
    env = {**os.environ, **({"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date} if date else {})}
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env)


def _land(repo: Path, rel: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(rel + "\n")
    _git(repo, "add", rel)
    _git(repo, "commit", "-qm", f"base touches {rel}", date=LATER)


def _filed(repo: Path, *, claim: bool, config: str = "") -> None:
    run_cli(repo, "init")
    if config:
        (repo / ".ddflow" / "config.toml").write_text(config)
    (repo / "mine").mkdir()
    (repo / "mine" / "a.py").write_text("a\n")
    (repo / ".gitignore").write_text(".ddflow/local/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    run_cli(repo, "phase", "add", "P", "--title", "phase")
    run_cli(repo, "task", "add", "T", "--phase", "P", "--title", "task", "--globs", "mine/*.py",
            "--body", "describes mine/a.py")  # fmt: skip
    if claim:
        code, out, err = run_cli(repo, "claim", "T")
        assert code == 0, (out, err)


def _brief(repo: Path) -> str:
    code, out, err = run_cli(repo, "brief", "--item", "T")
    assert code == 0, (out, err)
    return out


def test_the_brief_of_a_claimed_item_says_main_moved_once_and_only_for_its_files(repo):
    _filed(repo, claim=True)
    _land(repo, "elsewhere/x.py")  # not the item's files
    assert "main moved:" not in _brief(repo)
    _land(repo, "mine/b.py")
    said = _brief(repo)
    assert "main moved:" in said and "touch" in said and "run ddflow sync" in said
    assert "main moved:" not in _brief(repo)  # the same tip: once, its own fingerprint


def test_sync_notify_off_keeps_the_brief_quiet(repo):
    _filed(repo, claim=True, config='[sync]\nnotify = "off"\n')
    _land(repo, "mine/b.py")
    assert "main moved:" not in _brief(repo)


def test_the_brief_names_a_drifted_task_and_how_to_settle_it(repo):
    _filed(repo, claim=False, config="[freshness]\nwarn_commits = 1\n")
    assert "DRIFTED" not in _brief(repo)  # nothing landed since it was filed
    _land(repo, "mine/b.py")
    said = _brief(repo)
    assert "T has DRIFTED since it was filed: 1 commit on main touched your files" in said
    assert "REVISED" in said and "OBSOLETE" in said and "CONFIRMED" in said


def test_the_freshness_line_follows_the_freshness_knob(repo):
    _filed(repo, claim=False, config="[freshness]\nwarn_commits = 0\n")
    _land(repo, "mine/b.py")
    assert "DRIFTED" not in _brief(repo)  # 0 turns the warning off, here as at claim


def test_a_probe_does_not_remember_the_tip_and_a_finished_task_is_never_called_stale(monkeypatch):
    from types import SimpleNamespace

    from ddflow.api.lifecycle import brief_drift as BD

    seen: list[bool] = []
    monkeypatch.setattr(BD.DN, "line", lambda *a, **k: seen.append(k["once"]) or "main moved: 1")
    lease = SimpleNamespace(worktree="/w")
    item = SimpleNamespace(lease=lease, globs=["a.py"], removed=False, state="running")
    st = SimpleNamespace(items={"T": item})
    monkeypatch.setattr(BD.W, "load_path", lambda repo, wt: Path(wt))
    assert BD.moved(Path("/r"), None, st, "T") == "main moved: 1"
    assert BD.moved(Path("/r"), None, st, "T", dry_run=True) == "main moved: 1"
    assert seen == [True, False]
    done = SimpleNamespace(removed=False, state="done")
    cfg = SimpleNamespace(freshness=SimpleNamespace(warn_commits=1, block_commits=0))
    monkeypatch.setattr(
        BD.FR, "measure", lambda *a, **k: pytest.fail("a done task is not measured")
    )
    assert BD.stale_task(Path("/r"), cfg, SimpleNamespace(items={"T": done}), [], "T") == ""
    assert (
        BD.moved(Path("/r"), None, st, "") == ""
        and BD.stale_task(Path("/r"), cfg, st, [], "") == ""
    )


def test_a_lease_whose_worktree_is_gone_gives_no_line_and_no_traceback(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ddflow.api.lifecycle import brief_drift as BD

    item = SimpleNamespace(
        lease=SimpleNamespace(worktree=str(tmp_path / "gone")), globs=[], removed=False
    )
    st = SimpleNamespace(items={"T": item})
    assert BD.moved(tmp_path, None, st, "T") == ""  # the real notice, a missing directory
    monkeypatch.setattr(BD.DN, "line", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    assert BD.moved(tmp_path, None, st, "T") == ""
