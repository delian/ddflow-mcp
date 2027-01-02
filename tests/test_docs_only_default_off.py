"""Only the new skip is opt-in (operator 2026-12-12: "Keep it on").

The default tier, `python`, is what shipped before the item: a documents-only task runs the doc
pipeline, and a Python format or comment edit skips review and ci with a selected test run.
Everything the item adds needs `on` or `docs`. `tests/test_trivial_tier.py` is left as it was
and passes under the default."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from conftest import run_cli
from test_docs_only_skip_by_default import _add_commit, _paths, _state, _tree
from test_trivial_tier import _commit, _with_ci, _worktree_change

from ddflow.config import Config
from ddflow.core.model import Item
from ddflow.services import commentsyntax as CSX
from ddflow.services import docsonly as DO

ROOT = Path(__file__).resolve().parents[1]
OLD = "def f():\n    # old\n    return 1\n"
NEW_TIERS = ("on", "docs")


def _cfg(repo, tier: str = ""):
    cfg = _with_ci(Config.load(repo))
    if tier:
        cfg.gates.inert_change_tier = tier
    return cfg


def test_the_default_is_what_shipped_before_the_item():
    assert Config().gates.inert_change_tier == "python"
    assert CSX.settings(Config()).tier == "python"


def test_a_python_comment_edit_is_trivial_by_default_and_not_when_off(repo):
    it = _worktree_change(repo, "src/mod.py", OLD, OLD.replace("old", "new"))
    assert DO.trivial_kind(it, _cfg(repo), repo, _paths(repo, it)) == "python"
    assert not DO.diff_is_trivial(it, _cfg(repo, "off"), repo, _paths(repo, it))


@pytest.mark.parametrize(
    "path,old,new",
    [
        ("src/a.go", "// old\nfunc F() {}\n", "// new\nfunc F() {}\n"),
        ("src/mod.py", 'def f():\n    """old"""\n', 'def f():\n    """new"""\n'),
    ],
)
def test_what_the_item_adds_is_not_skipped_by_default(repo, path, old, new):
    it = _worktree_change(repo, path, old, new)
    assert not DO.diff_is_trivial(it, _cfg(repo), repo, _paths(repo, it))
    assert DO.diff_is_trivial(it, _cfg(repo, "on"), repo, _paths(repo, it))


def test_an_event_log_change_is_a_documents_change_only_when_opted_in():
    item = Item(id="X", kind="task", title="t")
    paths = [".ddflow/events/x.jsonl"]
    cfg = Config()
    assert not DO.diff_is_docs_only(item, cfg, paths)
    assert DO.diff_is_docs_only(item, cfg, ["docs/a.md"])  # shipped before the item
    for tier in NEW_TIERS:
        cfg.gates.inert_change_tier = tier
        assert DO.diff_is_docs_only(item, cfg, paths), tier


def test_a_documents_pipeline_gains_reader_gates_only_when_opted_in(repo):
    _commit(repo, "tests/docs_test.go", 'os.ReadFile("docs/guide.md")\n')
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    _add_commit(_tree(repo), "docs/guide.md", "words\n")
    item, pipe = _state(repo).items["T1"], ["docs", "merge"]
    for tier in ("", "off"):
        got = DO._with_readers(item, _cfg(repo, tier), repo, ["docs/guide.md"], pipe)
        assert got == pipe, tier
    for tier in NEW_TIERS:
        got = DO._with_readers(item, _cfg(repo, tier), repo, ["docs/guide.md"], pipe)
        assert got == ["docs", "unit_tests", "ci", "merge"], tier


def test_every_shipped_statement_of_the_default_says_python():
    template = tomllib.loads((ROOT / "ddflow/templates/default.d/gates.toml").read_text())
    assert template["gates"]["inert_change_tier"] == "python"
    note = ROOT / "ddflow/templates/upgrade/unreleased/knob_added.gates.inert_change_tier.toml"
    assert tomllib.loads(note.read_text())["change"][0]["new"] == '"python"'
    guide = (ROOT / "docs/guide/workflow.md").read_text()
    assert "`python` (default)" in guide
    assert "`off` (default)" not in guide and "`on` (default)" not in guide
    assert "Off by default" not in (ROOT / "README.md").read_text()
