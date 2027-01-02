"""'Fix the cause, don't avoid it' ships as a default rule (RULE-default-fix-not-avoid).

The operator asked for it in every project, so it is in the two texts each managed project
gets: the rules block of its agent files, and the workflow help. An upgrade names it too, or
a project adopted earlier would never hear of it. The wording is the operator's (Q63eaea19d0).
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from ddflow.services import help as H
from ddflow.services.adopt import adopt
from ddflow.services.adopt._rules import project_body

ROOT = Path(__file__).resolve().parents[1]
SHORT = (
    "**Fix the cause, don't avoid it.** No skip, retry, longer timeout or smaller run "
    "instead of a fix. A workaround needs its cause filed first."
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_the_managed_block_carries_the_rule_as_approved() -> None:
    assert SHORT in _flat(project_body())


def test_a_newly_adopted_project_gets_the_rule(tmp_path: Path) -> None:
    adopt(tmp_path, agents=["claude"], install_hooks=False)
    assert SHORT in _flat((tmp_path / "AGENTS.md").read_text(encoding="utf-8"))
    # Claude Code gets it through the import
    assert "@AGENTS.md" in (tmp_path / "CLAUDE.md").read_text(encoding="utf-8").splitlines()


def test_the_workflow_help_says_what_avoiding_is_and_when_a_workaround_is_allowed() -> None:
    text = H.render_topic("workflow")
    section = _flat(text.split("## Fix the cause, don't avoid it", 1)[1].split("\n## ", 1)[0])
    for way in (
        "a skip",
        "a retry",
        "a longer timeout",
        "fewer workers",
        "a narrower run",
        "a quarantine",
        "a faster or quieter machine",
    ):
        assert way in section, f"the help lost {way!r}"
    assert "its cause is filed as a bug before you use it" in section
    assert "that bug stays open until the cause is fixed" in section
    assert "a slower machine with fewer cores" in section


def test_an_upgrade_tells_an_older_project_about_the_rule() -> None:
    name = "feature.rule-fix-not-avoid.toml"
    notes = [p for p in (ROOT / "ddflow/templates/upgrade").rglob("*") if p.name == name]
    assert notes, "no upgrade note names the rule"
    change = tomllib.loads(notes[0].read_text(encoding="utf-8"))["change"][0]
    assert change["key"] == "rule-fix-not-avoid"
    assert change["impact"] == "additive"
