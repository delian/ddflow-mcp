"""Bb24dd5d331: a merge that leaves a pin file stale on main was only a progress line, so the
pin stayed red for days. `[merge].stale_pins = "refuse"` refuses a landing whose tree carries a
stale pin, naming the pin and the exact regenerate command; "warn" (default) keeps the
post-merge line (`[pins].merge_check`)."""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

from ddflow import api
from ddflow.api.lifecycle import merge_landing as ML
from ddflow.config import Config
from ddflow.config_sections.merge import MergeConfig
from ddflow.services import pins_refresh_main as PRM
from ddflow.services.ci.types import CANNOT_MERGE, Failure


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


FRESH_RECIPES = """\
[[pin]]
name = "fast-table"
files = ["table.txt"]
check = ["{python}", "-c", "import sys; sys.exit(open('table.txt').read().strip() != 'ok')"]
regen = ["{python}", "-c", "pass"]
"""


def _fresh_base_then_branch(repo: Path, branch_text: str) -> None:
    """The pin is CURRENT on main; the branch writes ``branch_text`` into the pinned file."""
    run_cli(repo, "init")
    (repo / ".ddflow" / "pins.toml").write_text(FRESH_RECIPES)
    (repo / "table.txt").write_text("ok\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    code, _o, err = run_cli(repo, "config", "merge.stale_pins", "refuse")
    assert code == 0, err
    # a derived table: its staleness is the only thing asked, not an approval (Bb63b008bba)
    code, _o, err = run_cli(repo, "config", "pins.derived", '["fast-table"]', "--local")
    assert code == 0, err
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "cfg")
    run_cli(repo, "task", "add", "T1", "--title", "edit", "--globs", "table.txt")
    code, out, err = run_cli(repo, "--json", "claim", "T1", agent="bot")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "table.txt").write_text(branch_text)
    _git(tree, "add", "table.txt")
    _git(tree, "commit", "-qm", "edit")
    return tree


def test_refuse_names_a_pin_only_the_branch_made_stale(repo):
    _fresh_base_then_branch(repo, "drifted\n")
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 3 and "fast-table" in out.reason, (out.exit, out.reason)


def test_refuse_lands_a_branch_whose_pins_are_current(repo):
    _fresh_base_then_branch(repo, "ok  \n")
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 0, out.reason


def test_refuse_holds_with_merge_check_off(repo):
    """roborev: `[pins].merge_check = off` only silences the post-merge line."""
    _fresh_base_then_branch(repo, "drifted\n")
    code, _o, err = run_cli(repo, "config", "pins.merge_check", "off")
    assert code == 0, err
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "cfg2")
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 3 and "fast-table" in out.reason, (out.exit, out.reason)


def test_refuse_reads_the_recipes_file_from_the_merged_branch(repo):
    tree = _fresh_base_then_branch(repo, "drifted\n")
    _git(tree, "mv", ".ddflow/pins.toml", ".ddflow/branch_pins.toml")
    # the branch's own committed config: `ddflow config` in a worktree writes the primary's
    config = tree / ".ddflow" / "config.toml"
    config.write_text(config.read_text() + '\n[pins]\nrecipes_file = ".ddflow/branch_pins.toml"\n')
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "move the recipes")
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 3 and "fast-table" in out.reason, (out.exit, out.reason)


def test_refuse_does_not_exempt_an_owner_of_another_target_commit(repo, monkeypatch):
    _claimed(repo, "refuse")
    monkeypatch.setattr(
        PRM,
        "read",
        lambda *_a, **_k: PRM.Owner(
            owner="refresh-owner",
            base="main",
            sha="an-older-target",
            started=1.0,
            ttl_s=3600,
            stale=["fast-table"],
        ),
    )
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 3 and "fast-table" in out.reason, (out.exit, out.reason)


@pytest.mark.parametrize(
    "report",
    [
        SimpleNamespace(stale=[], problem="the recipe reader failed", unavailable=[]),
        SimpleNamespace(
            stale=[],
            problem="",
            unavailable=[SimpleNamespace(name="fast-table", unavailable="timed out")],
        ),
    ],
)
def test_refuse_does_not_land_when_a_pin_cannot_be_checked(repo, monkeypatch, report):
    _claimed(repo, "refuse")
    monkeypatch.setattr(ML, "regenerate_pins", lambda *_a, **_k: report)
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 3, (out.exit, out.reason)
    assert "could not verify" in out.reason, out.reason


@pytest.mark.parametrize(
    ("path", "lands"), [(".ddflow/events/x.jsonl", True), ("other.txt", False)]
)
def test_the_owner_exemption_survives_only_event_log_commits(repo, monkeypatch, path, lands):
    """Main moves with every log commit; a code commit makes the owner's list out of date."""
    _claimed(repo, "refuse")
    seen = _git(repo, "rev-parse", "main")
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("" if path.startswith(".ddflow/") else "x\n")
    _git(repo, "add", "-f", path)
    _git(repo, "commit", "-qm", "moved")
    _owned_by_a_refresher(monkeypatch, seen)
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == (0 if lands else 3), (out.exit, out.reason)


def test_refuse_does_not_exempt_a_recipe_the_branch_changed(repo, monkeypatch):
    """The owner listed main's `fast-table`; the branch's own one is another pin."""
    tree = _fresh_base_then_branch(repo, "drifted\n")
    recipes = tree / ".ddflow" / "pins.toml"
    recipes.write_text(recipes.read_text().replace('["table.txt"]', '["table.txt", "extra.txt"]'))
    _git(tree, "commit", "-qam", "redefine the pin")
    _owned_by_a_refresher(monkeypatch, _git(repo, "rev-parse", "main"))
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 3 and "fast-table" in out.reason, (out.exit, out.reason)


def test_the_owner_exemption_ignores_extra_drift_on_a_pin_it_lists(repo, monkeypatch):
    """Operator decision Qf9036d04d6: exempt while the recipe is unchanged, drift or no drift."""
    _claimed(repo, "refuse")
    _owned_by_a_refresher(monkeypatch, _git(repo, "rev-parse", "main"))
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 0, out.reason


def test_the_exemption_compares_with_the_target_commit_not_the_primary_checkout(repo, monkeypatch):
    """An uncommitted edit in the primary equal to the branch's must not hide the change."""
    tree = _fresh_base_then_branch(repo, "drifted\n")
    changed = FRESH_RECIPES.replace('["table.txt"]', '["table.txt", "extra.txt"]')
    (tree / ".ddflow" / "pins.toml").write_text(changed)
    _git(tree, "commit", "-qam", "redefine the pin")
    _owned_by_a_refresher(monkeypatch, _git(repo, "rev-parse", "main"))
    (repo / ".ddflow" / "pins.toml").write_text(changed)
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 3 and "fast-table" in out.reason, (out.exit, out.reason)


@pytest.mark.parametrize("lost", ["the merged tree", "the target's tree"])
def test_refuse_does_not_land_when_a_tree_cannot_be_made(repo, monkeypatch, lost):
    _claimed(repo, "refuse")
    _owned_by_a_refresher(monkeypatch, _git(repo, "rev-parse", "main"))
    real = ML.merge_tree

    @contextmanager
    def no_tree(repo_, ref, base, *a, **k):
        if (ref == base) == (lost == "the target's tree"):
            yield None, Failure("could not create a scratch worktree", CANNOT_MERGE)
        else:
            with real(repo_, ref, base, *a, **k) as got:
                yield got

    monkeypatch.setattr(ML, "merge_tree", no_tree)
    out = api.merge_item(repo, "T1", agent="bot")
    assert out.exit == 3, (out.exit, out.reason)
    assert "could not verify" in out.reason and "scratch worktree" in out.reason, out.reason


def _owned_by_a_refresher(monkeypatch, sha: str) -> None:
    owner = PRM.Owner(
        owner="refresh-owner", base="main", sha=sha, started=1.0, ttl_s=3600, stale=["fast-table"]
    )
    monkeypatch.setattr(PRM, "read", lambda *_a, **_k: owner)
