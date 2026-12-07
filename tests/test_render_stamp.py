"""Generated views carry the log position they were rendered at, and doctor notes a stale one
(DOC-queue-render-stamp, R987035e5b4: QUEUE.md sat 9 days behind the log with no mark of its age)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ddflow.config import Config
from ddflow.core.model import State
from ddflow.views.markdown import (
    LogStamp,
    log_stamp,
    render_views,
    split_view,
    stamp_view,
    view_difference,
    write_views,
)
from ddflow.views.markdown import stale as SF
from ddflow.views.markdown.head import GENERATED
from ddflow.views.markdown.stale import stale_views


@dataclass
class Ev:
    ts: str
    id: str


STAMP = LogStamp("2026-11-27T10:00:00Z", "e0123456789a", 42)


def test_log_stamp_is_the_newest_event_and_independent_of_order() -> None:
    evs = [
        Ev("2026-11-01T00:00:00Z", "ea"),
        Ev("2026-12-01T00:00:00Z", "ebcdefghijklmn"),
        Ev("2026-11-30T00:00:00Z", "ec"),
    ]
    a = log_stamp(evs)
    assert a == log_stamp(list(reversed(evs)))
    assert a == LogStamp("2026-12-01T00:00:00Z", "ebcdefghijkl", 3)
    assert log_stamp([]) is None


def test_stamp_round_trips_through_the_header() -> None:
    text = stamp_view(GENERATED + "\n# body\n", log=STAMP)
    head, body = split_view(text)
    assert head is not None and head.log == STAMP and body == "# body\n"
    assert "as-of=2026-11-27T10:00:00Z log-head=e0123456789a events=42" in text.splitlines()[0]


def test_stamp_does_not_change_what_counts_as_the_same_view() -> None:
    plain = stamp_view(GENERATED + "\n# body\n")
    assert view_difference(stamp_view(GENERATED + "\n# body\n", log=STAMP), plain) == ""
    assert split_view(plain)[0].log is None


def test_write_views_stamps_and_keeps_a_current_stamp(tmp_path: Path) -> None:
    cfg, st = Config(), State()
    write_views(tmp_path, st, cfg, log=STAMP)
    q = tmp_path / "docs/ddflow/QUEUE.md"
    assert split_view(q.read_text())[0].log == STAMP
    # same body, newer log position: the file is not rewritten
    write_views(tmp_path, st, cfg, log=LogStamp("2026-12-06T00:00:00Z", "e999", 99))
    assert split_view(q.read_text())[0].log == STAMP
    # an unstamped current view gets its stamp once
    q.write_text(render_views(st, cfg)["QUEUE.md"])
    write_views(tmp_path, st, cfg, log=STAMP)
    assert split_view(q.read_text())[0].log == STAMP


def _stale_setup(tmp_path: Path, stamp: LogStamp | None) -> tuple[Config, dict[str, str]]:
    cfg = Config()
    want = render_views(State(), cfg)
    d = tmp_path / "docs/ddflow"
    d.mkdir(parents=True)
    old = stamp_view(GENERATED + "\n# an older body\n", log=stamp)
    (d / "QUEUE.md").write_text(old)
    return cfg, want


def test_a_stale_stamped_view_is_noted_after_the_limit(tmp_path: Path) -> None:
    cfg, want = _stale_setup(tmp_path, STAMP)
    from ddflow.core import clock

    day = 86400.0
    t0 = clock.parse_ts(STAMP.as_of).timestamp()
    assert SF.stale_views(tmp_path, cfg, want, now=t0 + 2 * day) == []
    notes = SF.stale_views(tmp_path, cfg, want, now=t0 + 9 * day)
    assert (
        len(notes) == 1 and "QUEUE.md is stale" in notes[0] and "2026-11-27T10:00:00Z" in notes[0]
    )
    assert "ddflow render" in notes[0]


def test_an_unstamped_stale_view_is_noted_at_once(tmp_path: Path) -> None:
    cfg, want = _stale_setup(tmp_path, None)
    notes = SF.stale_views(tmp_path, cfg, want, now=0.0)
    assert len(notes) == 1 and "before render stamps existed" in notes[0]


def test_a_current_view_is_never_stale_and_zero_turns_the_note_off(tmp_path: Path) -> None:
    cfg = Config()
    write_views(tmp_path, State(), cfg, log=STAMP)
    assert SF.stale_views(tmp_path, cfg, render_views(State(), cfg), now=1e12) == []
    cfg2, want = _stale_setup(tmp_path / "x", None)
    cfg2.docs.view_stale_s = 0
    assert SF.stale_views(tmp_path / "x", cfg2, want) == []


def test_doctor_findings_carry_the_stale_note(tmp_path: Path) -> None:
    """`doctor` hands `findings` the rendered views; the note comes out of them."""
    from ddflow.services import shared_files as SH

    cfg, want = _stale_setup(tmp_path, None)
    _problems, notes = SH.findings(tmp_path, cfg, want)
    assert any("docs/ddflow/QUEUE.md is stale" in n and "ddflow render" in n for n in notes)
    _p, plain = SH.findings(tmp_path, cfg, dict(want))
    assert not any("is stale" in n for n in plain)


def test_doctor_reports_a_stale_view(tmp_path: Path) -> None:
    """End to end: `ddflow doctor` names a view the log has moved past and the fix."""
    import subprocess
    import sys

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    run = [sys.executable, "-m", "ddflow", "--repo", str(tmp_path)]
    subprocess.run([*run, "init"], check=True, capture_output=True)
    d = tmp_path / "docs/ddflow"
    d.mkdir(parents=True, exist_ok=True)
    (d / "QUEUE.md").write_text(stamp_view(GENERATED + "\n# an older body\n"))
    out = subprocess.run([*run, "doctor"], capture_output=True, text=True)
    assert "docs/ddflow/QUEUE.md is stale" in out.stdout + out.stderr


def test_a_render_without_a_log_position_keeps_the_stamp(tmp_path: Path) -> None:
    cfg, st = Config(), State()
    write_views(tmp_path, st, cfg, log=STAMP)
    q = tmp_path / "docs/ddflow/QUEUE.md"
    before = q.read_text()
    write_views(tmp_path, st, cfg)
    assert q.read_text() == before


def test_a_timestamp_with_a_space_still_round_trips() -> None:
    for ts in (
        "2026-12-06 12:00:00",
        "2026-12-06_12:00:00Z",
        "a%20b c",
        "2026-12-06\u200310:00:00Z",
        "\u3000",
    ):
        log = LogStamp(ts, "abc123", 5)
        head, _ = split_view(stamp_view(GENERATED + "\n# b\n", log=log))
        assert head is not None and head.log == log, ts


def test_an_unreadable_stamp_is_noted_not_skipped(tmp_path: Path) -> None:
    cfg, want = _stale_setup(tmp_path, LogStamp("not-a-time", "abc", 1))
    notes = stale_views(tmp_path, cfg, want, now=1e12)
    assert len(notes) == 1 and "cannot be read" in notes[0]


def test_a_non_ascii_digit_event_count_is_not_a_stamp() -> None:
    line = GENERATED.replace(" -->", " as-of=2026-12-06T00:00:00Z log-head=abc events=\u00b2 -->")
    head, _ = split_view(line + "\n# b\n")
    assert head is not None and head.log is None


def test_a_space_separated_as_of_is_not_reported_unreadable(tmp_path: Path) -> None:
    cfg, want = _stale_setup(tmp_path, LogStamp("2026-11-27 10:00:00+00:00", "abc", 1))
    notes = stale_views(tmp_path, cfg, want, now=1e12)
    assert len(notes) == 1 and "cannot be read" not in notes[0]


def test_a_render_replaces_an_unreadable_stamp(tmp_path: Path) -> None:
    cfg, st = Config(), State()
    q = tmp_path / "docs/ddflow/QUEUE.md"
    q.parent.mkdir(parents=True)
    q.write_text(
        stamp_view(
            GENERATED + "\n" + render_views(st, cfg)["QUEUE.md"].split("\n", 1)[1],
            log=LogStamp("not-a-time", "abc", 1),
        )
    )
    write_views(tmp_path, st, cfg, log=STAMP)
    assert split_view(q.read_text())[0].log == STAMP
