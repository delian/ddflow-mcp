"""Bb24dd5d331: a merge that leaves a pin file stale on main was only a progress line, so the
pin stayed red for days. `[merge].stale_pins = "refuse"` refuses a landing whose tree carries a
stale pin, naming the pin and the exact regenerate command; "warn" (default) keeps the
post-merge line (`[pins].merge_check`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

from ddflow import api
from ddflow.config import Config
from ddflow.config_sections.merge import MergeConfig


@pytest.fixture(autouse=True)
def _outside_xdist(monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)


RECIPES = """\
[[pin]]
name = "fast-table"
files = ["table.txt"]
check = ["{python}", "-c", "import sys; sys.exit(1)"]
regen = ["{python}", "-c", "pass"]
"""


def _claimed(repo: Path, mode: str) -> None:
    run_cli(repo, "init")
    (repo / ".ddflow" / "pins.toml").write_text(RECIPES)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    if mode != "warn":
        code, _o, err = run_cli(repo, "config", "merge.stale_pins", mode)
        assert code == 0, err
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "cfg")
    run_cli(repo, "task", "add", "T1", "--title", "add a", "--globs", "a.py")
    code, out, err = run_cli(repo, "--json", "claim", "T1", agent="bot")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "a.py").write_text("x = 1\n")
    _git(tree, "add", "a.py")
    _git(tree, "commit", "-qm", "add a")


def test_the_knob_defaults_to_warn():
    assert MergeConfig().stale_pins == "warn"
    assert Config().merge.stale_pins == "warn"


def test_refuse_stops_a_merge_whose_tree_carries_a_stale_pin(repo):
    _claimed(repo, "refuse")
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 3, (out.exit, out.reason)
    assert "fast-table" in out.reason and "ddflow pins regenerate" in out.reason, out.reason
    assert "nothing was merged" in out.reason


def test_warn_still_lands_and_says_the_pin_is_stale(repo):
    _claimed(repo, "warn")
    code, out, err = run_cli(repo, "--json", "merge", "T1")
    assert code == 0, out + err
    assert "pins STALE after this merge: fast-table" in out + err
