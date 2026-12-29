"""B682828e354: a test that polls the fake agent's start records waits for a line to be whole.

The agent appends one JSON line per start. A poll that came while it wrote read half a line and raised
a JSONDecodeError in the middle of `wait_until`, on a busy host mostly."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_spawn_resume import _log, _starts

LINE = json.dumps({"argv": ["-p"], "prompt": "two\nlines, ünd more"})


@pytest.mark.parametrize("cut", [1, len(LINE) // 2, len(LINE) - 1, len(LINE)])
def test_a_line_still_being_written_is_not_there_yet(tmp_path, cut):
    _log(tmp_path).write_text(f"{LINE}\n{LINE[:cut]}", encoding="utf-8")
    assert _starts(tmp_path) == [json.loads(LINE)]
    _log(tmp_path).write_text(f"{LINE}\n{LINE}\n", encoding="utf-8")
    assert _starts(tmp_path) == [json.loads(LINE)] * 2


def test_a_whole_line_that_is_no_json_is_still_an_error(tmp_path):
    _log(tmp_path).write_text("not json\n", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        _starts(tmp_path)


def test_no_record_yet_is_no_start(tmp_path):
    assert _starts(tmp_path) == []
    _log(tmp_path).write_text("", encoding="utf-8")
    assert _starts(tmp_path) == []
