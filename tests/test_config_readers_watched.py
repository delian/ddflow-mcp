"""Each reader of the config files that asks `_is_code_tree` how strict to be is among the files whose
change on disk makes a running process lenient (B-merge-new-knob-valueerror). A file of its own: it
scans the whole package, so ci runs it for nearly every change."""

from __future__ import annotations

from pathlib import Path

from ddflow.config_sections._loaded import _READERS

ROOT = Path(__file__).resolve().parents[1]


def test_every_reader_that_asks_is_watched():
    asks = {
        f.relative_to(ROOT / "ddflow").as_posix()
        for f in (ROOT / "ddflow").rglob("*.py")
        if "_is_code_tree(" in f.read_text(encoding="utf-8")
    }
    unwatched = {a for a in asks if not any(a == r or a.startswith(r + "/") for r in _READERS)}
    assert asks and unwatched == {"services/configcompat.py"}, "that one only reports"
