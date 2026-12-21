"""A lane that ended its turn while its OWN detached job still runs (LN-headless-resume-on-job-end).

Headless lanes of some harnesses (opencode, kilo) start a long job (`ddflow job run ... ci`), end
their turn on an idle timeout and never resume on the wakeup they scheduled. The supervisor uses
this module to find the jobs the lane started under its own identity that still run, to say what
each did once it ended, and to word the continuation. Pure over the folded jobs: no process is
signalled, a job is never stopped.

Ports and adapters: no new port. Reused: `services.jobs` (job status and the log's exit marker,
the one reader of a job's process) and the filesystem read of the job's own log. New: this module
(the service layer: it finds and words, it never waits or resumes); the wait and the resume are
the use case in `api/spawn_supervise.job_follow_up`, which calls `spawn resume`.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...core.clock import epoch
from .. import jobs as J

#: Bytes of a finished job's log the continuation quotes (the tail: where the verdict is).
LOG_TAIL_BYTES = 600
#: The ``role`` the launcher writes on the job record of a lane's supervisor (`api.spawn_run`):
#: the supervisor is the waiter, so the wait never counts it. A tag at launch, not a parse of
#: ``command`` (which the log redacts and a look-alike command can imitate).
SUPERVISOR_ROLE = "lane-supervisor"


def own_live_jobs(jobs: Mapping[str, Any], item: str, holder: str) -> list[Any]:
    """The jobs ``holder`` started for ``item`` that are still running on this host, oldest first.
    A job another agent started, an ended one, or one that cannot be checked from here is not
    the lane's to wait for; nor is a job tagged ``SUPERVISOR_ROLE``: a resumed lane's own
    supervisor is recorded as a job of the holder, and waiting for it would wait for the waiter."""
    mine = [
        j
        for j in jobs.values()
        if j.item == item and j.by == holder and not j.ended_at and j.role != SUPERVISOR_ROLE
    ]
    return sorted((j for j in mine if J.status(j).state == "running"), key=lambda j: j.started_at)


def same_run(a: Any, b: Any) -> bool:
    """True when two registry reads are the same run of a lane (a resume or restart changes one)."""
    return (a.resumes, a.started_at) == (b.resumes, b.started_at)


def ended_since(jobs: Mapping[str, Any], item: str, holder: str, since: float) -> list[Any]:
    """The holder's own jobs for ``item`` that ENDED at or after ``since`` (epoch seconds): a job
    that finished in the moment between the lane's end and the follow-up's first look. Needs a
    ``since`` (0 = unknown: none), and leaves out the supervisor."""
    if since <= 0:
        return []
    out = [
        j
        for j in jobs.values()
        if j.item == item
        and j.by == holder
        and j.ended_at
        and j.role != SUPERVISOR_ROLE
        and epoch(str(j.ended_at)) >= since
    ]
    return sorted(out, key=lambda j: j.started_at)


def tail(log: str) -> str:
    """The end of a job's log, one block of text ("" when it cannot be read)."""
    try:
        data = Path(log).read_bytes()[-LOG_TAIL_BYTES:]
    except OSError:
        return ""
    return data.decode("utf-8", "replace").strip()


def outcome_line(job: Any) -> str:
    """What a job did, from the record and its log: `J1 exited 0`, or that it is gone."""
    st = J.status(job)
    return f"{job.id} {st.detail}"


def continuation(jobs: list[Any]) -> str:
    """The task a resumed session is told: which of its jobs ended and how, and to go on."""
    parts = []
    for j in jobs:
        end = tail(j.log)
        parts.append(
            f"- job {j.id} ({j.command[:120]}): {outcome_line(j)}"
            + (f"\n  log tail: {end}" if end else "")
        )
    return (
        "Your detached job(s) ended while your turn was over:\n"
        + "\n".join(parts)
        + "\nRead the result (`ddflow job status <id>`, the log), record the gate it answers, "
        "and go on with the item; do not end your turn while another job of yours runs."
    )
