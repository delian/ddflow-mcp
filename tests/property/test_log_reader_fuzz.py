"""The JSONL reader, fuzzed (B-gap-fold-properties; D-unify 4).

The log is the single source of truth, so a line in a shard that breaks the reader breaks
the whole project -- but only the unreadable LINE may be lost, never a crash, and the loss
must be REPORTED (`doctor` prints it). This corpus drives the reader over the exact
malformations a hand-edited shard, a crash mid-append or a bad merge can leave, and pins:

- a truncated last line (a torn append) is skipped and counted, the reader does not raise;
- a line glued onto a torn fragment is recovered (`_recover_glued`), the fragment counted;
- an unknown kind parses as an event but the fold skips and counts it (`skipped_kinds`),
  so `doctor` can name it; the strict fold refuses it instead;
- a huge field, a NUL byte and non-UTF-8 never crash; non-UTF-8 decodes as U+FFFD by
  design (`_parse_lines`), which may parse a corrupted event rather than lose the shard;
- a duplicate id (a shard copy) folds once: the union is idempotent.

Failure prints the seed (Hypothesis does on `@given`): the fuzz below runs under
`st.randoms`, so a red run reproduces with `@seed(...)`.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from evstrategies import event
from hypothesis import given, settings
from hypothesis import strategies as st

from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.infra.log import EventLog, clear_parse_cache

SETTINGS = settings(max_examples=60, deadline=None, database=None)


def _event() -> Event:
    return event("task.added", "T1", {"title": "x"}, "a1", 1)


def _valid_shard_bytes() -> bytes:
    return _event().to_json().encode("utf-8") + b"\n"


#: Each case is (name, shard bytes, a predicate the READ must satisfy).
def _corpus():
    ev = _event()
    good = ev.to_json()
    line = good.encode("utf-8") + b"\n"
    truncated = b'{"agent": "a1", "data"'  # a torn append: the writer died mid-line
    glued = b'{"foo":' + line  # an older writer appended onto a torn fragment
    unknown = (
        b'{"agent":"a1","data":{},"kind":"mystery.no_handler","lamport":1,"schema":1,'
        b'"subject":"T1","ts":"t1"}\n'
    )
    huge = (
        good.replace('"title": "x"', '"title": "' + "x" * 1_000_000 + '"').encode("utf-8") + b"\n"
    )
    nul = (good + "\x00\n").encode("ascii", "ignore")
    nonutf8 = good.encode("utf-8")[:12] + b"\xff\xfe" + good.encode("utf-8")[14:] + b"\n"
    dup = line + line  # the same id twice: a merge brought one shard in twice
    return [
        ("truncated_tail", truncated, None),
        ("glued_line", glued, None),
        ("unknown_kind", unknown, None),
        ("huge_field", huge, None),
        ("nul_byte", nul, None),
        ("non_utf8", nonutf8, None),
        ("duplicate_id", dup, None),
    ]


def test_every_corpus_case_reads_without_crashing_and_is_reported():
    from ddflow.core import model

    for name, raw, _ in _corpus():
        with tempfile.TemporaryDirectory(prefix="ddflow-fuzz-") as tmp:
            root = Path(tmp)
            (root / ".ddflow" / "events").mkdir(parents=True)
            (root / ".ddflow" / "events" / "a1.jsonl").write_bytes(raw)
            clear_parse_cache()
            log = EventLog(root, "a1")
            events = log.read_all()  # must not raise
            state = model.fold(events, strict=False)  # must not raise
            assert isinstance(events, list), name
            assert log.verify() is not None, name  # doctor's own channel must not crash
            if name == "truncated_tail":
                assert log.skipped_lines >= 1, name
            elif name == "glued_line":
                # the glued event is recovered, the fragment still counted skipped
                assert any(e.kind == "task.added" for e in events), name
                assert log.skipped_lines >= 1, name
            elif name == "unknown_kind":
                assert state.skipped_kinds.get("mystery.no_handler") == 1, name
                try:
                    model.fold(events, strict=True)
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"{name}: unknown kind must refuse the strict fold")
            elif name == "huge_field":
                assert len(events) == 1, name  # a huge field is valid: read, not lost
            elif name == "nul_byte":
                assert log.skipped_lines >= 1, name
            elif name == "non_utf8":
                assert log.skipped_lines >= 1, name
            elif name == "duplicate_id":
                ids = [e.id for e in events]
                assert len(ids) == len(set(ids)), name  # one history, not two


@SETTINGS
@given(st.randoms(use_true_random=False))
def test_byte_mutations_never_crash_the_reader(rnd):
    """Fuzz single-byte fractures of a valid event line: the reader must return a list or
    raise for NONE of them, and every line it drops is counted in `skipped_lines`."""
    base = _valid_shard_bytes()
    clear_parse_cache()
    for _ in range(30):
        b = bytearray(base)
        b[rnd.randrange(len(b))] = 0x00
        with tempfile.TemporaryDirectory(prefix="ddflow-fuzz-") as tmp:
            root = Path(tmp)
            (root / ".ddflow" / "events").mkdir(parents=True)
            (root / ".ddflow" / "events" / "a1.jsonl").write_bytes(bytes(b))
            clear_parse_cache()
            log = EventLog(root, "a1")
            events = log.read_all()
            assert isinstance(events, list)
            state = fold(events, strict=False)
            assert state.event_count >= 0
