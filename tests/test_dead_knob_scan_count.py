"""B34968ed20a: the shrink check of the dead-knob allowlist scans the tree once, not once per entry.

It ran the whole scan for each of 20 entries: 102 s, the longest test of every ci."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# By name, not by an import statement: `bug fixed --landed` places what this file imports on the old
# commits too, and the ratchet is what the fix changed there.
ratchet = importlib.import_module("test_ratchet_no_dead_knobs")


def test_the_allowlist_is_checked_against_one_scan(monkeypatch):
    entries = {"a.one": "why", "a.two": "why", "b.three": "why"}
    scans: list[int] = []

    def scan(*_args):
        scans.append(1)
        return list(entries)

    monkeypatch.setattr(ratchet, "KNOWN_UNREAD", entries)
    monkeypatch.setattr(ratchet, "dead_knobs", scan)
    ratchet.test_the_allowlist_only_shrinks()
    assert len(scans) == 1
