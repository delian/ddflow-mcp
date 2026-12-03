"""The shipped and installed drivers explain how to run the roadmap review cadences."""

import re
from pathlib import Path

from ddflow.api.roadmap import OPS

ROOT = Path(__file__).resolve().parents[1]


def _roadmap_paragraph(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    cadences = text.split("### 2f. Check the cadences\n", 1)[1].split("\n---", 1)[0]
    paragraphs = [
        paragraph for paragraph in cadences.split("\n\n") if "`roadmap_review`" in paragraph
    ]
    assert len(paragraphs) == 1, f"{path} must explain roadmap review in its cadences section"
    return paragraphs[0]


def test_both_drivers_explain_roadmap_review_cadences_and_commands():
    packaged = _roadmap_paragraph(ROOT / "ddflow/templates/drivers/implement-phase.md")
    installed = _roadmap_paragraph(ROOT / "docs/ddflow/drivers/implement-phase.md")
    assert packaged == installed

    for cadence in ("roadmap_review", "phase_review:<phase>", "roadmap_full_review"):
        assert f"`{cadence}`" in packaged

    operations = set(re.findall(r"`ddflow roadmap review ([a-z]+)", packaged))
    assert {"run", "full", "collect", "rollback"} <= operations <= set(OPS)
    assert "wait for operator approval" in packaged
