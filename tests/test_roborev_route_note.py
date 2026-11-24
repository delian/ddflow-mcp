"""A roborev job that ended failed names its agent route and WHY (B7b2a87d547).

Every standards job ended failed within a minute and the gate said only "ended failed: it will
never carry a review". The cause was in the job record (`error`: 'Authentication Error, Key is
blocked' for the pinned route, a 404 for the backup): a dead reviewer route and its cause belong
in the note, bounded, so the person sees which route to repoint (.roborev.toml `model`).
"""

from __future__ import annotations

from ddflow.services import roborev as RR

JOB = {
    "id": 5000,
    "status": "failed",
    "agent": "kilo",
    "model": "extkimi/Kimi-K3.1-Pro",
    "git_ref": "b4240c166f0f4ffc313391c6a9894b3ed2f9d91c",
    "job_type": "review",
    "error": "agent: kilo failed\nstderr: Error: Authentication Error, Key is blocked. "
    "Update via `/key/unblock` if you're an admin.\n: exit status 1",
}


def test_an_ended_wait_names_the_route_and_its_cause():
    res = RR._ended(JOB, 5000, "/repo")
    assert res is not None
    assert "kilo/extkimi/Kimi-K3.1-Pro" in res.note, res.note
    assert "Key is blocked" in res.note, res.note


def test_the_no_review_note_names_the_route_and_its_cause():
    note = RR._no_review_note([JOB], JOB["git_ref"])
    assert "kilo/extkimi/Kimi-K3.1-Pro" in note and "Key is blocked" in note, note


def test_the_cause_is_one_bounded_line_and_absent_when_the_job_has_none():
    long = {**JOB, "error": "stderr: " + "x" * 5000}
    note = RR._no_review_note([long], JOB["git_ref"])
    assert len(note) < 700 and "\n" not in note, len(note)
    bare = {k: v for k, v in JOB.items() if k != "error"}
    assert "cause" not in RR._no_review_note([bare], JOB["git_ref"])
