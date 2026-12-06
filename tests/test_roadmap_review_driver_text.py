"""The shipped and installed drivers explain how to run the roadmap review cadences."""

import re
from pathlib import Path

from ddflow.api.roadmap import OPS
from ddflow.services.phase_start import cadence_name
from ddflow.services.roadmap_review.due import PASS_NAMES
from ddflow.surfaces.cli import build_parser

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

    for cadence in (*PASS_NAMES, cadence_name("<phase>")):
        assert f"`{cadence}`" in packaged

    parser = build_parser()
    commands = {
        command: parser.parse_args(command.replace("<phase>", "P").replace("<run>", "R").split())
        for command in re.findall(r"`ddflow ([^`]+)`", packaged)
    }
    assert "cadence" in commands
    assert "roadmap review full" in commands
    assert commands["roadmap review full --phase <phase>"].phase == "P"
    operations = {
        args.action
        for args in commands.values()
        if args.cmd == "roadmap" and args.roadmap_cmd == "review"
    }
    assert {"run", "full", "collect", "rollback"} <= operations <= set(OPS)
    sentences = " ".join(packaged.split()).removesuffix(".").split(". ")
    assert "Proposals wait for operator approval" in sentences
    assert (
        "`ddflow roadmap review rollback <run>` undoes a run "
        "if the affected items have stayed unchanged"
    ) in sentences
