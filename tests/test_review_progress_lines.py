"""B-review-gate-output-buffered: a running review says, per chunk and flushed, WHICH reviewer
is on it and the chunk's state (waiting / reviewed with k findings / truncated / quota /
timeout), and `ddflow review status ITEM` reads the same lines back from the detached job log."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from test_review_chunks import _api_repo

from ddflow.adapters.reviewer_clients import DID_NOT_CONVERGE, TRUNCATED
from ddflow.services.review.runner import _Progress

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

GOOD = "STATUS: NO FINDINGS"


def _progress(reviewer: str = "fake") -> tuple[_Progress, list[str]]:
    lines: list[str] = []
    return _Progress([["a.py"], ["b.py"]], time.time(), 60, lines.append, reviewer=reviewer), lines


@pytest.mark.parametrize(
    ("got", "state"),
    [
        (("", f"{TRUNCATED} spent 4096 reasoning tokens"), "truncated"),
        (("", "HTTP 429 rate limit exceeded"), "quota"),
        (("", f"{DID_NOT_CONVERGE} command timed out after 60s"), "timeout"),
        ((GOOD, ""), "reviewed"),
        (("", "connection refused"), "NOT reviewed"),
    ],
)
def test_a_settled_chunk_names_its_reviewer_and_state(got, state):
    p, lines = _progress()
    p.settled(0, got)
    assert len(lines) == 1
    assert lines[0].startswith("  [fake] chunk 1/2 (a.py): "), lines
    assert state in lines[0], lines


def test_the_waiting_line_names_the_reviewer():
    p, lines = _progress("kimi")
    p.tick([0, 1])
    assert lines[0].startswith("  [kimi] ... waiting on 2 of 2 chunk(s)"), lines


def test_chunk_lines_reach_the_caller_before_the_round_ends(repo, tmp_path):
    """The reviewer's answer to chunk b waits for a file the test writes once chunk a's
    line has been reported: a review that held its lines to the end would never release it."""
    import ddflow.api.review as api
    from test_review_chunk_progress import _gated_second

    gate = tmp_path / "release"
    _api_repo(repo, tmp_path, _gated_second(gate))
    (repo / "a.py").write_text("x = 1  # quick " + "p" * 60 + "\n")
    (repo / "b.py").write_text("y = 2  # SLOWCHUNK " + "p" * 60 + "\n")
    lines: list[str] = []

    def on_progress(line: str) -> None:
        lines.append(line)
        if "[fake] chunk" in line and "(a.py)" in line:
            gate.write_text("go")

    out = api.review(repo, gate="critic", item="T1", on_progress=on_progress)
    assert out.data["outcome"] == "passed", out.reason
    chunk = [x for x in lines if "] chunk " in x]
    first = {n: next(i for i, x in enumerate(chunk) if n in x) for n in ("(a.py)", "(b.py)")}
    assert first["(a.py)"] < first["(b.py)"], lines


def test_review_status_reads_the_detached_job_log(repo):
    import ddflow.api.review_status as RSt

    jobs = repo / ".ddflow" / "local" / "jobs"
    jobs.mkdir(parents=True)
    (jobs / "T1-20260101T000000.log").write_text("old\n")
    new = jobs / "T1-20260102T000000.log"
    new.write_text("→ fake (x) reviewing 9 chars from y\n  [fake] chunk 1/2 (a.py): reviewed, 0 finding(s), 3s\n")
    out = RSt.status(repo, "T1")
    assert out.exit == 0, out.reason
    assert out.data["log"] == str(new)
    assert out.data["chunks"] == [{"reviewer": "fake", "chunk": 1, "of": 2, "state": "reviewed"}]
    assert "chunk 1/2" in out.data["text"]


def test_review_status_without_a_log_says_so(repo):
    import ddflow.api.review_status as RSt

    out = RSt.status(repo, "T1")
    assert out.exit == 2, out.reason  # nothing to read: never read as 0
    assert "no review log" in out.reason
