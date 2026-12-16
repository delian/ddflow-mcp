"""Bbf898f1137: a descriptor that says nothing about a field carries no value for it.

The per-harness fact tests (``test_descriptor_<id>_headless.py``) demand a ``[facts]`` entry for
every value of ``[headless]``, ``[autonomy]`` and ``[detect]``. A field whose DEFAULT is a value
(``lane_end_timeout_s = 30``) therefore gave every descriptor a value none of them wrote, and five
of those tests went red. The rule kept here: a default is empty; a value comes from the file, and
the file sources it.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from ddflow.services import harnessreg as HR
from ddflow.services import harnessv2 as V2
from ddflow.services.harnessv2 import DescriptorError

ROOT = Path(__file__).resolve().parents[1]
#: The sections whose every value the per-harness fact tests want sourced.
SECTIONS = {"headless": V2.Headless, "autonomy": V2.Autonomy, "detect": V2.Detect}
IDS = sorted(HR.ids())


def _given(harness: str) -> set[str]:
    """``section.key`` of every key the shipped file itself writes in the three sections."""
    out, section = set(), ""
    for line in (ROOT / f"ddflow/harnesses/{harness}.toml").read_text("utf-8").splitlines():
        if m := re.match(r"\[([a-z_]+)\]\s*$", line):
            section = m.group(1)
        elif line.startswith("["):
            section = ""
        elif section in SECTIONS and (m := re.match(r"([a-z_0-9]+)\s*=", line)):
            out.add(f"{section}.{m.group(1)}")
    return out


@pytest.mark.parametrize("section", SECTIONS)
def test_a_section_nobody_wrote_carries_no_value(section):
    kind = SECTIONS[section]
    empty = kind()
    carried = [f.name for f in dataclasses.fields(kind) if getattr(empty, f.name)]
    assert carried == [], (
        f"[{section}] defaults that read as a value the descriptor gave: {carried}"
    )


@pytest.mark.parametrize("harness", IDS)
def test_every_value_a_descriptor_carries_in_these_sections_is_written_in_its_file(harness):
    h, written = HR.get(harness), _given(harness)
    carried = {
        f"{sec}.{f.name}"
        for sec, kind in SECTIONS.items()
        for f in dataclasses.fields(kind)
        if getattr(getattr(h, sec, None), f.name, None)
    }
    assert carried <= written, (
        f"{harness}: values no line of its file gives: {sorted(carried - written)}"
    )


def _with_end_command() -> list[str]:
    return [i for i in IDS if (head := HR.get(i).headless) and head.lane_end_argv]


def test_an_end_command_states_how_long_it_may_take_and_sources_it():
    declaring = _with_end_command()
    assert declaring, "no shipped descriptor has an end-of-lane command: this test checks nothing"
    for harness in declaring:
        h = HR.get(harness)
        assert h.headless.lane_end_timeout_s > 0
        fact = h.facts.get("headless.lane_end_timeout_s")
        assert fact is not None and fact["src"] and fact["d"], harness


def test_an_end_command_without_its_timeout_is_refused():
    harness = _with_end_command()[0]
    raw = (ROOT / f"ddflow/harnesses/{harness}.toml").read_text("utf-8")
    raw, n = re.subn(r"(?m)^lane_end_timeout_s = .*\n", "", raw, count=1)
    assert n == 1
    with pytest.raises(DescriptorError, match=r"lane_end_argv needs headless\.lane_end_timeout_s"):
        HR.parse(raw, harness)
