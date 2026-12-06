"""Regression tests for B-redstate-side-merges: red-branch policy on side merges.

1. Hotfix back-merge targets in `ddflow.api.lifecycle.merge._finish_merge` must obey
   `[merge].when_main_red` (`hold`, `promiscuous`, `warn`, `allow`) against the back-merge
   target's red state, not land blindly via `W.merge_into`.
2. `ddflow cleanup --apply` in `ddflow.services.cleanup.actions.apply` must obey
   `[merge].when_main_red` against `base` before landing an unmerged `DONE` item's branch.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from conftest import pass_pipeline, run_cli
from helpers import git as _git
from helpers import state as _state

from ddflow import api
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import baseline_store as BS
from ddflow.services import mainwatch as MW

PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider"
RED_ID = "tests/test_red.py::test_red"

FILES = {
    "pytest.ini": "[pytest]\n",
    "pkg/__init__.py": "",
    "pkg/calc.py": "def double(x):\n    return 2 * x\n",
    "pkg/lonely.py": "VALUE = 1\n",
    "tests/test_calc.py": (
        "from pkg.calc import double\n\n\ndef test_double():\n    assert double(2) == 4\n"
    ),
    "tests/test_red.py": ("def test_red():\n    assert True\n"),
}


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _commit_files(root: Path, files: dict[str, str], message: str) -> str:
    _write(root, files)
    _git(root, "add", *files)
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _record(repo: Path, sha: str, failing: dict[str, str]) -> None:
    command = MW.suite_command(repo, Config.load(repo))
    BS.baseline_for(repo, sha, command, lambda: BS.Measured(dict(failing)), keep_days=14)


def _setup_gitflow_red_develop(repo: Path, mode: str) -> tuple[str, str]:
    """Create a gitflow repo where `main` is green and `develop` is RED."""
    run_cli(repo, "init")
    run_cli(repo, "config", "flow.model", "gitflow")
    run_cli(repo, "config", "merge.when_main_red", mode)
    run_cli(repo, "config", "gate.unit_tests.command", PYTEST)

    main_sha = _commit_files(repo, FILES, "sources on main")
    _record(repo, main_sha, {})

    _git(repo, "checkout", "-q", "-b", "develop")
    dev_sha = _commit_files(repo, {"dev.md": "dev\n"}, "dev commit")
    _record(repo, dev_sha, {RED_ID: "bang"})
    # Keep primary on main so develop is a side target (or vice-versa); either way
    # develop's red state must be checked.
    _git(repo, "checkout", "-q", "main")

    cfg = Config.load(repo)
    st = _state(repo)
    assert not MW.current(repo, cfg, st, branch="main").red
    assert MW.current(repo, cfg, st, branch="develop").red
    return main_sha, dev_sha


def _claim_and_commit_hotfix(repo: Path, item: str, files: dict[str, str]) -> Path:
    run_cli(
        repo,
        "task",
        "add",
        item,
        "--title",
        f"{item} hotfix",
        "--globs",
        ",".join(files),
        "--tags",
        "hotfix",
    )
    code, out, err = run_cli(repo, "--json", "claim", item, "--agent", "worker")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    _commit_files(tree, files, f"{item}: fix")
    pass_pipeline(repo, item, omit=("merge",))
    return tree


def test_hotfix_back_merge_is_held_when_develop_is_red_and_mode_is_hold(repo: Path) -> None:
    _main_sha, dev_before = _setup_gitflow_red_develop(repo, "hold")
    _claim_and_commit_hotfix(repo, "H1", {"pkg/calc.py": "def double(x):\n    return x + x\n"})

    out = api.merge_item(repo, "H1", agent="worker")
    assert out.exit == 0, getattr(out, "reason", "")
    # Production (main) landed, but develop (red under hold) must NOT be back-merged.
    assert out.data["back_merged"] == [], out.data
    assert "develop" in out.data["kept_reason"], out.data
    assert _git(repo, "rev-parse", "develop") == dev_before


def test_hotfix_back_merge_promiscuous_holds_uncovered(repo: Path) -> None:
    _main_sha, dev_before = _setup_gitflow_red_develop(repo, "promiscuous")

    # H1 changes pkg/lonely.py (no covering test) -> main lands, develop back-merge is held.
    _claim_and_commit_hotfix(repo, "H1", {"pkg/lonely.py": "VALUE = 2\n"})
    out1 = api.merge_item(repo, "H1", agent="worker")
    assert out1.exit == 0, getattr(out1, "reason", "")
    assert out1.data["back_merged"] == [], out1.data
    assert "develop" in out1.data["kept_reason"], out1.data
    assert _git(repo, "rev-parse", "develop") == dev_before


def test_hotfix_back_merge_promiscuous_lands_covered(repo: Path) -> None:
    _main_sha, dev_before = _setup_gitflow_red_develop(repo, "promiscuous")

    # H2 changes pkg/calc.py (covered by tests/test_calc.py which passes standalone) ->
    # main lands AND develop back-merge lands!
    _claim_and_commit_hotfix(repo, "H2", {"pkg/calc.py": "def double(x):\n    return x + x\n"})
    out2 = api.merge_item(repo, "H2", agent="worker")
    assert out2.exit == 0, getattr(out2, "reason", "")
    assert out2.data["back_merged"] == ["develop"], out2.data
    assert _git(repo, "rev-parse", "develop") != dev_before


def _setup_red_main_for_cleanup(repo: Path, mode: str) -> str:
    run_cli(repo, "init")
    run_cli(repo, "config", "merge.when_main_red", mode)
    run_cli(repo, "config", "gate.unit_tests.command", PYTEST)
    first = _commit_files(repo, FILES, "sources")
    _record(repo, first, {})
    second = _commit_files(repo, {"base.md": "base\n"}, "red base")
    _record(repo, second, {RED_ID: "bang"})
    assert MW.current(repo, Config.load(repo), _state(repo), branch="main").red
    return second


def _done_item_with_unmerged_worktree(repo: Path, item: str, files: dict[str, str]) -> Path:
    run_cli(repo, "task", "add", item, "--title", item, "--globs", ",".join(files))
    code, out, err = run_cli(repo, "--json", "claim", item, "--agent", "worker")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    _commit_files(tree, files, f"{item}: commit")
    # Mark item DONE in the log without merging its branch into main, so cleanup plans action="merge".
    EventLog(repo, "worker").append("item.completed", item, {"by": "worker"})
    run_cli(repo, "release", item, "--agent", "worker")
    return tree


def test_cleanup_apply_holds_merge_when_main_is_red_and_mode_is_hold(repo: Path) -> None:
    _setup_red_main_for_cleanup(repo, "hold")
    tree = _done_item_with_unmerged_worktree(
        repo, "T1", {"pkg/calc.py": "def double(x):\n    return x + x\n"}
    )
    main_before = _git(repo, "rev-parse", "main")

    out = api.cleanup(repo, apply=True, agent="sweeper")

    assert _git(repo, "rev-parse", "main") == main_before, (
        f"cleanup --apply merged into red main under hold: {out.data['performed']}"
    )
    assert tree.exists(), "cleanup --apply removed unmerged worktree when merge was held"
    row = next(t for t in out.data["trees"] if t["item"] == "T1")
    assert row["action"] == "", row
    assert "hold" in row["done"].lower() or "red" in row["done"].lower(), row


def test_cleanup_apply_promiscuous_holds_uncovered_and_merges_covered(repo: Path) -> None:
    _setup_red_main_for_cleanup(repo, "promiscuous")
    t1_tree = _done_item_with_unmerged_worktree(repo, "T1", {"pkg/lonely.py": "VALUE = 2\n"})
    main_before = _git(repo, "rev-parse", "main")

    out1 = api.cleanup(repo, apply=True, agent="sweeper")
    assert _git(repo, "rev-parse", "main") == main_before, (
        f"cleanup --apply merged uncovered change into red main: {out1.data['performed']}"
    )
    assert t1_tree.exists()
    row1 = next(t for t in out1.data["trees"] if t["item"] == "T1")
    assert row1["action"] == "", row1
    assert "promiscuous" in row1["done"].lower(), row1

    t2_tree = _done_item_with_unmerged_worktree(
        repo, "T2", {"pkg/calc.py": "def double(x):\n    return x + x\n"}
    )
    main_before_t2 = _git(repo, "rev-parse", "main")
    out2 = api.cleanup(repo, apply=True, agent="sweeper")
    assert _git(repo, "rev-parse", "main") != main_before_t2, (
        f"cleanup --apply did not merge covered change under promiscuous: {out2.data}"
    )
    assert not t2_tree.exists()
