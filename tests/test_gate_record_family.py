"""One family_of (B-uni-gate-record.1-family): a model's family is `config.family_for`'s answer,
asked with the project's `[agent].families` or without them, and nowhere else."""

from __future__ import annotations

import ast
from pathlib import Path

from ddflow import config
from ddflow.config import Config
from ddflow.services import gates as G
from ddflow.services import review as R

ALWAYS = True  # scans the source as text: no import closure reaches it (Bc2e84ec92f)


def test_the_old_review_name_is_the_one_implementation():
    assert R.family_of is config.family_for
    assert R.family_of("claude-sonnet-5") == "anthropic" and R.family_of("acme-1") == ""


def test_the_gate_view_is_the_same_question_with_the_projects_map():
    cfg = Config()
    cfg.agent.families = {"acme": "acme-labs"}
    assert G.family_of("acme-7b", cfg) == config.family_for("acme-7b", cfg.agent.families)
    assert G.family_of("acme-7b", cfg) == "acme-labs"
    assert R.family_of("acme-7b") == "", "the shipped map alone does not know it"
    assert G.family_of("claude-sonnet-5", Config()) == R.family_of("claude-sonnet-5")


def _modules(root: Path):
    for p in sorted(root.rglob("*.py")):
        yield p, ast.parse(p.read_text())


def test_no_module_defines_a_family_rule_of_its_own():
    """The rule is `family_for` in config_sections/agent.py; `family_of` exists once, as the
    cfg-taking view, and the other name is an alias. No module reads the shipped hints table
    itself, by any name (an import alias included)."""
    root = Path(__file__).resolve().parents[1] / "ddflow"
    defs = sorted(
        f"{p.relative_to(root)}:{n.name}"
        for p, tree in _modules(root)
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name in ("family_of", "family_for")
    )
    assert defs == [
        "config_sections/agent.py:family_for",
        "services/gates/reviewers.py:family_of",
    ], defs
    readers = sorted(
        str(p.relative_to(root))
        for p, tree in _modules(root)
        if p.relative_to(root).as_posix() not in ("config_sections/agent.py", "config/__init__.py")
        and any(
            (isinstance(n, ast.Name) and n.id == "FAMILY_HINTS")
            or (isinstance(n, ast.Attribute) and n.attr == "FAMILY_HINTS")
            or (isinstance(n, ast.alias) and n.name == "FAMILY_HINTS")
            for n in ast.walk(tree)
        )
    )
    assert readers == [], readers
