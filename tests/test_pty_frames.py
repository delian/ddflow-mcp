"""The pty tests' io-log reader (`pty_support.frames`) reads a log that is being appended to."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pty_support import frames

from ddflow.services import lane_iolog as IO


def test_frames_leaves_the_line_still_being_written_to_the_next_read(tmp_path):
    """The supervisor appends while a test reads: a torn last line is not a frame yet
    (B20580b2b59). A damaged line that IS complete still fails."""
    log = tmp_path / IO.FILE
    log.write_text('{"dir": "out", "data": "a"}\n{"dir": "o')
    assert [f["data"] for f in frames(tmp_path)] == ["a"]
    log.write_text('{"dir": "o\n')
    with pytest.raises(json.JSONDecodeError):
        frames(tmp_path)


def test_frames_of_a_log_rotated_away_under_the_read_are_none_yet(monkeypatch, tmp_path):
    """The file is there to look at and gone by the time it is read."""
    log = tmp_path / IO.FILE
    log.write_text('{"dir": "out", "data": "a"}\n')
    real_read_text = Path.read_text

    def rotate_before_read(self: Path, *args, **kwargs):
        if self == log and log.exists():
            log.rename(tmp_path / "io.1.jsonl")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", rotate_before_read)
    assert frames(tmp_path) == []
    assert (tmp_path / "io.1.jsonl").exists(), "the read was never reached: nothing was rotated"
