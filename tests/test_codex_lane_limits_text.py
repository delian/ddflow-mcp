"""FL-codex-lane-says-limits: an edit-only lane is told what will not work inside the confinement.

The limits are what the offline run of 2026-12-24 observed (research Rd845420887); a lane that
knows them does not spend turns finding out. No agent runs here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.services.lanes import confine as CF

#: what fails -> the words that name it
LIMITS = {
    "a command with a tty": ("tty=true", "write_stdin"),
    "multiprocessing semaphores": ("multiprocessing", "/dev/shm"),
    "listing a parent directory": ("list a parent", "rootdir"),
    "creating at the worktree top level": ("top level", ".pytest_cache", ".venv"),
    "unix sockets": ("Unix sockets",),
}


@pytest.mark.parametrize("what", sorted(LIMITS))
def test_the_instructions_the_lane_reads_name_each_limit(what):
    text = CF.instructions("lane-1", "T-1", Path("/w"))
    for words in LIMITS[what]:
        assert words in text, f"{what}: the instructions do not say {words!r}"


@pytest.mark.parametrize("what", sorted(LIMITS))
def test_the_codex_lane_doc_names_each_limit(what):
    doc = Path(__file__).resolve().parents[1] / "docs" / "ddflow" / "codex-lane.md"
    text = " ".join(doc.read_text(encoding="utf-8").split())
    for words in LIMITS[what]:
        assert words.casefold() in text.casefold(), f"{what}: the doc does not say {words!r}"


def test_the_instructions_stay_short():
    """They ride in front of every edit-only lane's prompt."""
    assert len(CF.instructions("lane-1", "T-1", Path("/w"))) < 1500
