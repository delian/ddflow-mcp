"""The Cursor driver delta says what the descriptor and the writers now do
(B-cursor-docs-stale-hooks-door: it still said the lane door's location was unknown and left
hooks unmentioned)."""

from __future__ import annotations

from pathlib import Path

from ddflow.services import harnessreg

DELTA = Path(__file__).resolve().parent.parent / "ddflow/templates/drivers/deltas/cursor.md"


def _text() -> str:
    return " ".join(DELTA.read_text(encoding="utf-8").split())


def test_the_delta_names_the_probed_lane_door_not_an_unknown_one():
    text = _text()
    assert "the docs do not say where" not in text
    assert "HOME/.cursor/mcp.json" in text
    assert "XA-lane-home-dir-door" in text
    assert "NOT verified" in text  # headless loading of that door is still unproven
    cursor = next(h for h in harnessreg.load() if h.id == "cursor")
    assert "HOME/.cursor/mcp.json" in cursor.mcp.note  # the fact the delta repeats


def test_the_delta_says_adopt_installs_prompt_capture_and_hooks_install_the_rest():
    text = _text()
    assert ".cursor/hooks.json" in text
    assert "ddflow hooks install --harness cursor" in text
    assert "no hook writer" not in text and "no writer" not in text


def test_the_delta_says_what_doctor_lists_for_the_approval_step():
    text = _text()
    assert "ddflow harness doctor cursor" in text and "NOT VERIFIED" in text
