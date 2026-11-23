"""The periodic roadmap review is documented (RR-docs, D-roadmap-review-modes).

The guide and the help topic must say what the code does: every `[roadmap]` knob, every operation,
the four mechanical classes, the cadence defaults, rollback, the approval route and the MCP spelling.
A knob or an operation added without a line in the docs fails here, not in a reader's confusion."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.config_sections._docs import DECLARED
from ddflow.services import help as H
from ddflow.services.roadmap_review import classes as C

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "guide" / "roadmap-review.md"
TOPIC = ROOT / "ddflow" / "templates" / "prompts" / "help" / "roadmap_review.md"
OPS = (
    "lint",
    "check",
    "run",
    "plan",
    "apply",
    "rollback",
    "list",
    "prepare",
    "full",
    "collect",
    "stop",
)


def _text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


ROADMAP_KNOBS = sorted(k.split(".", 1)[1] for k in DECLARED if k.startswith("roadmap."))


def test_the_guide_has_a_title_and_links_back_to_the_front_door():
    text = _text(GUIDE)
    assert text.startswith("# ") and "](../../README.md" in text


@pytest.mark.parametrize("knob", ROADMAP_KNOBS)
def test_every_roadmap_knob_is_in_the_guide_and_in_the_help_topic(knob):
    assert f"`{knob}`" in _text(GUIDE), f"docs/guide/roadmap-review.md never names `{knob}`"
    assert f"`{knob}`" in _text(TOPIC), f"the help topic never names `{knob}`"


@pytest.mark.parametrize("op", OPS)
def test_every_operation_is_documented(op):
    """Both pages spell each operation as its command, `roadmap review <op>`: a bare word anywhere
    in the prose would count ("list", "run", "plan"), so only the command counts."""
    assert f"roadmap review {op}" in _text(GUIDE) or f"op={op}" in _text(GUIDE), op
    assert f"roadmap review {op}" in _text(TOPIC), (
        f"the help topic never shows `roadmap review {op}`"
    )


def test_the_operations_listed_are_exactly_the_ones_the_command_has():
    from ddflow.api import roadmap as R

    assert set(OPS) == set(R.OPS)


def test_the_four_mechanical_classes_and_rollback_and_the_approval_route_are_explained():
    guide, topic = _text(GUIDE), _text(TOPIC)
    for cls in C.MECHANICAL:
        assert f"`{cls}`" in guide and f"`{cls}`" in topic, cls
    for must in ("rollback", "roadmap.apply", "--approval", "--yes --reason", "snapshot", "RRP-"):
        assert must in guide, must
    assert "machine-local" in guide and "reviewer_launch" in guide


def test_the_cadence_defaults_agree_with_the_knobs():
    from ddflow.config import Config

    r = Config.load(Path(__file__).parent).roadmap
    guide = _text(GUIDE)
    assert (
        f"every {int(r.review_every_days)} days" in guide
        and f"every {int(r.full_review_every_days)} days" in guide
    )
    assert f"`phase_review_every_days` | `{int(r.phase_review_every_days)}`" in guide
    assert f"`mode` | `{r.mode}`" in guide and f"`max_mechanical` | `{r.max_mechanical}`" in guide


def test_the_help_topic_is_registered_shipped_and_listed():
    assert "roadmap_review" in H.TOPICS
    assert TOPIC.is_file() and _text(TOPIC).startswith("# ")


def test_the_mcp_spelling_has_no_tool_of_its_own_and_a_prompt_example():
    guide = _text(GUIDE)
    assert "ddflow_view action=roadmap op=run" in guide and "no tool of its own" in guide
    assert "Run the roadmap review" in guide  # a prompt example


def test_the_readme_gains_no_roadmap_review_section():
    readme = _text(ROOT / "README.md")
    assert (
        "## The periodic roadmap review" not in readme
        and "# The periodic roadmap review" not in readme
    )
