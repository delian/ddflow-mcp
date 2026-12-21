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

import shlex
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import jobs as J

#: Bytes of a finished job's log the continuation quotes (the tail: where the verdict is).
LOG_TAIL_BYTES = 600


#: The ends an automatic resume on a job's end may follow: the lane ended its turn (unfinished) or
#: was stopped for silence (idle_timeout). An operator's stop, a budget stop, a crash or an auth
#: failure are deliberate or fatal: those stay on the manual `spawn resume` path.
RESUMABLE_ENDS = ("unfinished", "idle_timeout")


def own_live_jobs(
    jobs: Mapping[str, Any], item: str, holder: str, supervisor: str = ""
) -> list[Any]:
    """The jobs ``holder`` started for ``item`` that are still running on this host, oldest first.
    A job another agent started, an ended one, or one that cannot be checked from here is not
    the lane's to wait for; nor is a lane supervisor (its command names ``supervisor``): a
    resumed lane's own supervisor is recorded as a job of the holder, and waiting for it would
    wait for the waiter."""
    mine = [
        j
        for j in jobs.values()
        if j.item == item
        and j.by == holder
        and not j.ended_at
        and not _is_supervisor(j.command, supervisor)
    ]
    return sorted((j for j in mine if J.status(j).state == "running"), key=lambda j: j.started_at)


def _is_supervisor(command: Any, supervisor: str) -> bool:
    """True when ``command`` is the supervisor launch itself: ``<python> -m <supervisor> ...`` (python = ``sys.executable`` or a ``python*`` name)
    (the exact argv ``spawn_run`` builds) or the module as argv[0]. A mention anywhere else, or
    a command shlex cannot parse, is an ordinary job."""
    if not supervisor:
        return False
    if isinstance(command, str):
        try:
            argv = shlex.split(command)
        except ValueError:
            return False
    else:
        argv = [str(a) for a in command]
    if not argv:
        return False
    python = argv[0] == sys.executable or Path(argv[0]).name.startswith("python")
    return argv[0] == supervisor or (python and argv[1:3] == ["-m", supervisor])


def same_run(a: Any, b: Any) -> bool:
    """True when two registry reads are the same run of a lane (a resume or restart changes one)."""
    return (a.resumes, a.started_at) == (b.resumes, b.started_at)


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
