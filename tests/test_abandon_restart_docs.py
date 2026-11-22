"""DG-abandon-restart: an abandoned item can be restarted, and every place that meets one says how.

`ddflow claim` on an abandoned item revived it silently, and neither `abandon --help`, the
workflow guide nor the cleanup advice named a restart path.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.core.model import ABANDONED, Item
from ddflow.services.cleanup.model import TreeState
from ddflow.services.cleanup.plan import _classify

ROOT = Path(__file__).resolve().parents[1]
OK = 0


def test_abandon_help_names_the_restart_path(repo):
    code, out, err = run_cli(repo, "abandon", "--help")
    text = out + err
    assert code == OK
    assert "restart" in text.lower()
    assert "ddflow claim <id>" in text
    assert "block <id> --reopen" in text


def test_claim_of_an_abandoned_item_says_it_restarts_it(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--tags", "no-deps")
    assert run_cli(repo, "abandon", "T1", "--reason", "dropped for now")[0] == OK
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree")
    assert code == OK, (out, err)
    assert "was abandoned" in out
    assert "dropped for now" in out
    assert "restart" in out.lower()
    # over --json too: the same fact, a field
    run_cli(repo, "release", "T1")
    run_cli(repo, "abandon", "T1", "--reason", "again")
    code, out, _ = run_cli(repo, "--json", "claim", "T1", "--no-worktree")
    assert code == OK and "restarted_abandoned" in out


def test_cleanup_advice_for_an_abandoned_item_names_the_restart_command():
    t = TreeState(name="DG-x", path="/nonexistent", branch="ddflow/DG-x", item="DG-x", ahead=2)
    item = Item(id="DG-x", kind="task", state=ABANDONED)
    t.item_state = ABANDONED
    _classify(t, item, "", "main", "/nonexistent", [])
    assert t.kind == "unmerged"
    assert "ddflow claim DG-x" in t.done
    assert "ddflow cleanup" not in t.done or "abandon" in t.done


def test_workflow_guide_has_the_restart_recipe():
    text = (ROOT / "docs" / "guide" / "workflow.md").read_text(encoding="utf-8")
    assert "Restarting an abandoned item" in text
    assert "ddflow claim <id>" in text
