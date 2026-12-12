"""The comment and document skip is opt-in (operator 2026-12-12: "Land, skip off by default").

With the shipped defaults only what already shipped before the item holds: a documents-only
task runs the doc pipeline. Comment edits and ddflow's own log layer keep review and ci."""

from __future__ import annotations

import tomllib
from pathlib import Path

from test_docs_only_skip_by_default import _paths
from test_trivial_tier import _with_ci, _worktree_change

from ddflow.config import Config
from ddflow.services import commentsyntax as CSX
from ddflow.services.docsonly import diff_is_docs_only, diff_is_trivial

ROOT = Path(__file__).resolve().parents[1]
OLD = "def f():\n    # old\n    return 1\n"


def test_the_tier_is_off_until_a_project_turns_it_on():
    assert Config().gates.inert_change_tier == "off"
    assert CSX.settings(Config()).tier == "off"


def test_a_comment_edit_keeps_review_and_ci_by_default(repo):
    it = _worktree_change(repo, "src/mod.py", OLD, OLD.replace("old", "new"))
    cfg = _with_ci(Config.load(repo))
    assert not diff_is_trivial(it, cfg, repo, _paths(repo, it))
    cfg.gates.inert_change_tier = "on"
    assert diff_is_trivial(it, cfg, repo, _paths(repo, it))


def test_an_event_log_change_is_a_documents_change_only_when_opted_in():
    from ddflow.core.model import Item

    item, cfg = Item(id="X", kind="task", title="t"), Config()
    paths = [".ddflow/events/x.jsonl"]
    assert not diff_is_docs_only(item, cfg, paths)
    assert diff_is_docs_only(item, cfg, ["docs/a.md"])  # shipped before the item
    cfg.gates.inert_change_tier = "docs"
    assert diff_is_docs_only(item, cfg, paths)


def test_every_shipped_statement_of_the_default_says_off():
    template = tomllib.loads((ROOT / "ddflow/templates/default.toml").read_text())
    assert template["gates"]["inert_change_tier"] == "off"
    note = ROOT / "ddflow/templates/upgrade/unreleased/knob_added.gates.inert_change_tier.toml"
    assert tomllib.loads(note.read_text())["change"][0]["new"] == '"off"'
    guide = (ROOT / "docs/guide/workflow.md").read_text()
    assert "`off` (default)" in guide and "`on` (default)" not in guide
    assert "Off by default" in (ROOT / "README.md").read_text()
