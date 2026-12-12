"""DX-roborev-wait-no-review: ddflow wraps the roborev wait by polling `roborev list --json`
status, so a job that is merely queued reads as RUNNING (waitable), never as a vanished
one -- `roborev show --job N` prints 'no review found' for an unfinished job, and
`roborev wait --job N` cannot tell live from gone either. The list is the one truthful
source, so the wait polls it and says running vs failed itself."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ddflow.services import roborev as RR

#: The fake roborev: `list --json` cats `$FAKE_STATUS_FILE` (the test rewrites it between
#: polls), `wait --job` exits $FAKE_WAIT_EXIT, `show --job` prints $FAKE_SHOW_TEXT. Every
#: call is logged with its arguments; a list read serving a done job also logs `done-served`
#: so a test can assert trap calls never precede the done read.
FAKE = r"""#!/bin/sh
echo "$@" >> "$FAKE_LOG"
case "$1" in
  list) if [ "${FAKE_RAW_SET:-0}" = 1 ]; then printf '%s' "$FAKE_LIST_RAW"; exit "${FAKE_LIST_EXIT:-0}"; fi
        cat "$FAKE_STATUS_FILE"
        grep -q '"status": "done"' "$FAKE_STATUS_FILE" && echo done-served >> "$FAKE_LOG"
        exit 0 ;;
  wait) exit "${FAKE_WAIT_EXIT:-0}" ;;
  show) [ -n "$FAKE_SHOW_FAIL" ] && exit 1; echo "${FAKE_SHOW_TEXT:-Review for job 7: no issues}" ;;
esac
"""

QUEUED = '[{"id": 7, "status": "queued", "git_ref": "a..abcdef0", "agent": "kilo", "model": "x"}]'
DONE = '[{"id": 7, "status": "done", "git_ref": "a..abcdef0", "agent": "kilo", "model": "x"}]'
FAILED = '[{"id": 7, "status": "failed", "git_ref": "a..abcdef0", "agent": "kilo", "model": ""}]'


def _fake_clock(monkeypatch, step: float = 1.0) -> tuple[list[float], list[float]]:
    """`monotonic` that advances ``step`` per call, so a wait of N seconds IS N/step-ish
    calls; a small step lets a test live through several polls inside one bound. The sleep
    stub RECORDS every requested span and refuses a negative one (a negative sleep raises
    in production too), so a poll can never sneak an out-of-bound nap past a test."""
    ticks = [0.0]
    sleeps: list[float] = []

    def mono() -> float:
        ticks.append(ticks[-1] + step)
        return ticks[-1]

    def _sleep(s: float) -> None:
        assert s >= 0, f"sleep({s}) of a negative span past the bound"
        sleeps.append(s)

    monkeypatch.setattr(RR, "monotonic", mono)
    monkeypatch.setattr(RR, "sleep", _sleep)
    return ticks, sleeps


def _setup(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    exe = bin_ / "roborev"
    exe.write_text(FAKE)
    exe.chmod(0o755)
    log = tmp_path / "log"
    status = tmp_path / "status.json"
    status.write_text(QUEUED)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("FAKE_STATUS_FILE", str(status))
    monkeypatch.setenv("FAKE_WAIT_EXIT", "0")
    monkeypatch.setenv("FAKE_SHOW_TEXT", "Review for job 7: no issues")
    return repo, log


def test_a_queued_job_is_polled_until_the_list_says_done(tmp_path, monkeypatch):
    """While the list says queued the wait POLLS (running, never failed); the done flips the
    job's caller-side, and only THEN are `wait`/`show` consulted for the review."""
    repo, log = _setup(tmp_path, monkeypatch)
    _fake_clock(monkeypatch)
    ticks = []

    def flip_once_done() -> None:
        ticks.append("t")
        (tmp_path / "status.json").write_text(DONE)

    out = RR.wait_job(repo, 7, 30, on_tick=flip_once_done)
    calls = log.read_text().splitlines()
    assert out.review is not None and out.review.job == 7 and out.review.reviewer == "x"
    assert out.live is False and out.note == ""
    assert "wait --job 7" in calls and "show --job 7" in calls  # consulted once done
    mark = calls.index("done-served")  # wait/show came after a list read served done
    assert calls.index("wait --job 7") > mark and calls.index("show --job 7") > mark


def test_still_running_at_the_bound_says_running_not_failed(tmp_path, monkeypatch):
    repo, _ = _setup(tmp_path, monkeypatch)
    _fake_clock(monkeypatch)
    out = RR.wait_job(repo, 7, 1)
    assert out.review is None and out.live is True
    assert "still queued" in out.note and "running, not failed" in out.note


def test_zero_bound_reads_the_status_once_and_reports_it_live(tmp_path, monkeypatch):
    repo, log = _setup(tmp_path, monkeypatch)
    _fake_clock(monkeypatch)
    out = RR.wait_job(repo, 7, 0)
    assert out.live is True and out.review is None
    assert "still queued" in out.note
    calls = log.read_text().splitlines()
    assert len(calls) == 1  # ONE request: the status read the verdict reports
    assert calls[0].startswith("list --json")  # ... and it is the LIST read, nothing else


def test_a_failed_job_is_ended_failed_not_a_wait_and_never_a_review(tmp_path, monkeypatch):
    repo, log = _setup(tmp_path, monkeypatch)
    (tmp_path / "status.json").write_text(FAILED)
    _fake_clock(monkeypatch)
    out = RR.wait_job(repo, 7, 30)
    assert out.review is None and out.live is False
    assert "ended failed" in out.note and "re-run" in out.note
    calls = log.read_text().splitlines()
    # an ended job is only ever LISTED: `roborev wait --job` of a failed job is exactly the
    # call that can block or print 'no review found', so it must not be made for one
    assert calls and all(c.startswith("list") for c in calls)


def test_a_done_job_whose_wait_exits_oddly_is_unjudged_not_findings(tmp_path, monkeypatch):
    """roborev wait exits 0 pass / 1 fail, nothing else: a code it never means (a signal, an
    unknown exit) is a verdict nobody gave, so the text is unjudged, never findings."""
    repo, _ = _setup(tmp_path, monkeypatch)
    (tmp_path / "status.json").write_text(DONE)
    monkeypatch.setenv("FAKE_WAIT_EXIT", "2")
    _fake_clock(monkeypatch)
    out = RR.wait_job(repo, 7, 30)
    assert out.review is None and "unjudged" in out.note and "exit 2" in out.note


def test_a_tick_that_overshoots_the_bound_ends_live_never_a_negative_sleep(tmp_path, monkeypatch):
    """A slow lease renewal that eats the rest of the bound must return the LIVE verdict; a
    negative sleep span would raise and lose the wait's answer."""
    repo, _ = _setup(tmp_path, monkeypatch)
    clock, _ = _fake_clock(monkeypatch)
    ticked = [0]

    def slow_tick() -> None:
        ticked[0] += 1
        for _ in range(60):
            clock.append(clock[-1] + 1.0)  # the renewal consumes the remaining budget

    def no_negative_sleep(s: float) -> None:
        assert s >= 0, f"sleep({s}) of a negative span past the bound"
        for _ in range(60):
            pass

    monkeypatch.setattr(RR, "sleep", no_negative_sleep)
    monkeypatch.setattr(RR, "monotonic", lambda: clock.append(clock[-1] + 1.0) or clock[-1])
    out = RR.wait_job(repo, 7, 10, on_tick=slow_tick)
    assert out.live is True and "still queued" in out.note and "not failed" in out.note
    # the lease keeper really RAN each poll and its slow renewal really ate the bound: the
    # clock's jump is the tick's 60-step advance, never the 1-step poll steps alone
    assert ticked[0] >= 1 and clock[-1] > 60


def test_a_job_the_list_no_longer_has_is_vanished_distinct_from_running(tmp_path, monkeypatch):
    """The title bug: roborev's own 'no review found'. ddflow says the job is GONE (re-enqueue),
    not 'keep waiting' -- a live job names running, a gone one names re-run."""
    repo, _ = _setup(tmp_path, monkeypatch)
    (tmp_path / "status.json").write_text("[]")
    _fake_clock(monkeypatch)
    out = RR.wait_job(repo, 7, 30)
    assert out.review is None and out.live is False
    assert "no job 7" in out.note and "re-run" in out.note


def test_a_bound_elapsed_between_polls_returns_live_without_another_read(tmp_path, monkeypatch):
    """The bound checked only AFTER a list read would overshoot it by that read's own
    `_TIMEOUT_S`: the sleep ends at the deadline, and the next thing asked must be the bound
    answer, never one more (up to 30s) list."""
    repo, log = _setup(tmp_path, monkeypatch)
    clock, _ = _fake_clock(monkeypatch)  # clock is the ticks list the nap elapses on
    sleeps: list[float] = []

    def leap_past_deadline(s: float) -> None:
        sleeps.append(s)
        # the nap ELAPSES what was asked: with s = the whole remaining bound the clock lands
        # on the deadline, which is exactly the branch under test (the read must not happen)
        clock.append(clock[-1] + s)

    monkeypatch.setattr(RR, "sleep", leap_past_deadline)
    out = RR.wait_job(repo, 7, 5)
    calls = log.read_text().splitlines()
    assert len(calls) == 1  # the one read before the bound ran out
    assert calls[0].startswith("list --json")
    assert out.live is True and out.review is None and "still queued" in out.note
    assert sleeps and all(0 <= s <= 5 for s in sleeps)  # the nap sat inside the 5s bound


def test_the_trap_primitives_are_never_called_while_the_list_says_queued(tmp_path, monkeypatch):
    """A live job is only ever LISTED: `wait`/`show` fires after the list said done, so their
    'no review found' wording can never classify a running job."""
    repo, log = _setup(tmp_path, monkeypatch)
    _, sleeps = _fake_clock(monkeypatch, 0.3)
    out = RR.wait_job(repo, 7, 3)  # still queued when the 3s bound runs out
    assert out.live is True
    calls = log.read_text().splitlines()
    assert calls and all(c.startswith("list") for c in calls)
    reads = len(calls)
    assert reads >= 2  # it really polled through the bound, never once
    assert sleeps and all(0 <= s <= 3 for s in sleeps)  # every nap inside the 3s bound


def test_a_job_without_a_readable_status_is_unchecked_not_ended(tmp_path, monkeypatch):
    """An absent status is NOT an ended job: 'ended' would order a re-enqueue over a job that
    may still be running -- the exact live/dead blur this module exists to end."""
    repo, _ = _setup(tmp_path, monkeypatch)
    (tmp_path / "status.json").write_text('[{"id": 7, "git_ref": "a..abcdef0", "agent": "kilo"}]')
    monkeypatch.setattr(RR, "sleep", lambda s: None)
    out = RR.wait_job(repo, 7, 3)
    assert out.review is None and out.live is True  # pollable, not terminal-ended
    assert "no readable status" in out.note and "will never carry a review" not in out.note


def test_a_last_read_cut_by_the_bound_reports_the_job_live_not_unchecked(tmp_path, monkeypatch):
    """B6d9614c705: the last ask gets only what is left of the bound (down to 0.05 s), so on
    any host it is cut off when a poll lands just short of the deadline. That is the bound
    lapsing on a job just read as live, not a list that could not be read."""
    repo, _ = _setup(tmp_path, monkeypatch)
    now, asked = [0.0], []
    real = RR._read_list

    def read(exe, where, timeout):
        asked.append(timeout)
        if len(asked) == 1:
            return real(exe, where)
        now[0] += timeout  # the ask runs into its cap, as a real slow one does
        return [], RR._CutOff(f"timed out after {timeout} seconds")

    monkeypatch.setattr(RR, "_read_list", read)
    monkeypatch.setattr(RR, "monotonic", lambda: now[0])
    monkeypatch.setattr(RR, "sleep", lambda s: now.__setitem__(0, now[0] + s - 0.01))
    out = RR.wait_job(repo, 7, 3)
    assert len(asked) == 2 and asked[1] == RR._FLOOR_S  # the cut ask really happened
    assert out.review is None and out.live is True
    assert "still queued" in out.note and "could not be read" not in out.note


@pytest.mark.parametrize("past_deadline", [False, True], ids=["inside-bound", "after-it"])
def test_a_list_that_fails_for_its_own_reason_is_still_unchecked(
    tmp_path, monkeypatch, past_deadline
):
    """Only the bound's own cut reads as live: any other failure says so, even one that comes
    back after the deadline."""
    repo, _ = _setup(tmp_path, monkeypatch)
    now, asked = [0.0], []
    real = RR._read_list

    def read(exe, where, timeout):
        asked.append(timeout)
        if len(asked) == 1:
            return real(exe, where)
        now[0] += 1000 if past_deadline else 0
        return [], "the daemon went away"

    monkeypatch.setattr(RR, "_read_list", read)
    monkeypatch.setattr(RR, "monotonic", lambda: now[0])
    monkeypatch.setattr(RR, "sleep", lambda s: None)
    out = RR.wait_job(repo, 7, 3)
    assert out.live is False and "the daemon went away" in out.note


def test_a_real_list_that_outlasts_its_cap_is_the_bounds_own_cut(tmp_path, monkeypatch):
    """The same, through a real `roborev list` subprocess: the first answers, the next never
    does within the cap. A stopped clock makes the cap the whole bound, ample for the first."""
    repo, _ = _setup(tmp_path, monkeypatch)
    asked = tmp_path / "asked"
    (tmp_path / "bin" / "roborev").write_text(
        FAKE.replace("list) ", f'list) [ -e "{asked}" ] && exec sleep 60; : > "{asked}"; ', 1)
    )
    monkeypatch.setattr(RR, "monotonic", lambda: 0.0)
    monkeypatch.setattr(RR, "sleep", lambda s: None)
    out = RR.wait_job(repo, 7, 10)
    assert out.live is True and "still queued" in out.note


@pytest.mark.parametrize(
    ("raw", "exit", "needle"),
    [
        ("", 0, "no JSON"),  # exit 0 and nothing printed: never an empty job list
        ("not json", 0, "no JSON"),  # unparsable output
        ("{}", 0, "no job list"),  # parseable but not a list
        ("[9]", 0, "no job records"),  # a list of non-records
        ("null", 0, "hold no job 7"),  # the one fine 'this repository has no jobs'
        ("oops", 1, "could not be read"),  # the ask itself failed
    ],
)
def test_an_unreadable_list_read_is_said_so_never_an_empty_job_list(
    tmp_path, monkeypatch, raw, exit, needle
):
    repo, _ = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_LIST_RAW", raw)
    monkeypatch.setenv("FAKE_RAW_SET", "1")
    monkeypatch.setenv("FAKE_LIST_EXIT", str(exit))
    out = RR.wait_job(repo, 7, 0)
    assert out.review is None and out.live is False and needle in out.note


@pytest.mark.parametrize(
    ("status_file", "wait_exit", "want"),
    [
        (DONE, "0", 0),  # clean
        (DONE, "1", 1),  # findings
        (QUEUED, "0", 2),  # still running at the zero bound
        ("[]", "0", 2),  # vanished: re-enqueue
    ],
)
def test_main_exits_by_the_verdict(tmp_path, monkeypatch, status_file, wait_exit, want):
    """The CLI's 0 / 1 / 2 contract: a wait that could not tell is NEVER a pass."""
    repo, _ = _setup(tmp_path, monkeypatch)
    (tmp_path / "status.json").write_text(status_file)
    monkeypatch.setenv("FAKE_WAIT_EXIT", wait_exit)
    monkeypatch.setattr(RR, "sleep", lambda s: None)
    assert RR.main(["--job", "7", "--repo", str(repo), "--wait-s", "0"]) == want


def test_main_keeps_a_negative_wait_s_negative(tmp_path, monkeypatch):
    """Negative --wait-s stays ONE poll even with a live job: the 900s default would keep
    polling and read the list again (the fake clock skips 100s per call, so 900s = ~9 reads)."""
    repo, log = _setup(tmp_path, monkeypatch)
    clock, _ = _fake_clock(monkeypatch, 100.0)
    assert RR.main(["--job", "7", "--repo", str(repo), "--wait-s", "-5"]) == 2  # live: never a pass
    reads = [c for c in log.read_text().splitlines() if c.startswith("list")]
    assert len(reads) == 1, clock


def test_a_clean_verdict_whose_body_could_not_be_read_is_never_a_pass(
    tmp_path, monkeypatch, capsys
):
    """A done job whose `show` could not be read is UNJUDGED evidence: exit 2, never a pass"""
    repo, _ = _setup(tmp_path, monkeypatch)
    (tmp_path / "status.json").write_text(DONE)
    monkeypatch.setenv("FAKE_SHOW_FAIL", "1")
    monkeypatch.setattr(RR, "sleep", lambda s: None)
    assert RR.main(["--job", "7", "--repo", str(repo), "--wait-s", "0"]) == 2
    assert "body could not be read" in capsys.readouterr().out
