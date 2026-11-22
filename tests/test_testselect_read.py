"""The one read-or-empty the test-selection modules share (DX-changes-since-dup, D1)."""

from __future__ import annotations

from pathlib import Path

from ddflow.services import testidents as TI
from ddflow.services import testreach as TR
from ddflow.services import testselect as TS


def test_an_unreadable_or_missing_file_reads_as_empty_and_bad_bytes_are_replaced(tmp_path):
    (tmp_path / "ok.py").write_text("x = 1\n")
    (tmp_path / "bad.py").write_bytes(b"caf\xe9 = 1\n")
    assert TR.read_text_or_empty(tmp_path / "ok.py") == "x = 1\n"
    assert TR.read_text_or_empty(tmp_path / "missing.py") == ""
    assert TR.read_text_or_empty(tmp_path) == ""  # a directory is not readable text
    assert "�" in TR.read_text_or_empty(tmp_path / "bad.py")


def test_the_modules_use_that_one_spelling_and_keep_none_of_their_own():
    assert not hasattr(TS, "_read") and not hasattr(TI, "_read")
    assert TI.module_text is TR.read_text_or_empty
    for mod in (TS, TI):  # no private read-or-empty under another name either
        src = Path(mod.__file__).read_text(encoding="utf-8")
        assert 'except OSError:\n        return ""' not in src
