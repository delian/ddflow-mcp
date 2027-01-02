"""`job run|add|list|end` -- long-running processes an item is waiting on."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..adapters import digest, fsio
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.clock import Clock
from ..core import clock
from ..core import ids as IDS
from ..core import outcome as O
from ..infra import worktree as W
from ..services import forbidden_runners as FR
from ..services import jobs as J
from ..services.lanes import unit as UNIT
from ..services.logview import transaction_state, used_now, view_state
from ._base import _load
from .lifecycle.claim import _merged_by

#: Where launched jobs write their output: under `.ddflow/local/`, which `init` ignores.
JOB_LOG_DIR = ".ddflow/local/jobs"
#: How long after its start a job that ALREADY EXITED 0 still answers for the same command: the
#: retry of a caller that was told its call failed. A running job always answers.
REPEAT_WINDOW_S = 60
#: One launcher of an item's jobs at a time, so that two calls at once start one job.
_RUN_LOCK_WAIT_S = 60


def _row(job, st) -> dict[str, Any]:

    s = J.status(job)
    return {
        "id": job.id,
        "item": job.item,
        "status": s.state,
        "detail": s.detail,
        "exit_code": s.exit_code,
        "pid": job.pid,
        "host": job.host,
        "command": job.command,
        "log": job.log,
        "started_at": job.started_at,
        "by": job.by,
        "note": job.note,
    }


def _not_held(log, cfg, it) -> O.Outcome | None:
    """A refusal unless the caller holds a live lease on the item.

    A job is where the RESOURCES are actually used, so starting one must pass through
    the claim that checked them. Without this an agent refused `claim` for want of GPUs
    could `job run` the training anyway -- found by driving the MCP surface end to end.

    "Live" under the same window `claim` uses (ttl + grace), and the remedy depends on
    whose lease it is: telling an agent to `claim` an item someone else holds sends it
    into a second refusal (roborev 833).
    """
    now = time.time()
    lease = it.lease
    live = lease is not None and lease.live(now, cfg.lease.grace_s)
    if live and lease.holder == log.agent_id:
        return None
    if not live and it.merged_sha and not it.terminal:
        return _landed(log, it)
    if live:
        why = (
            f"{it.id} is held by {lease.holder}, not you. Wait for it to be released, or "
            f"take other work -- a job runs under the claim of whoever does the work."
        )
    else:
        why = (
            f"{it.id} is not claimed by you. `ddflow claim {it.id}` first: the claim is "
            f"what checks its files and resources against everyone else's."
        )
    return O.refused("job.started", why, id="")


def _landed(log, it) -> O.Outcome | None:
    """A job of an item that has landed and awaits `complete`: the merge released the lease, and
    a re-claim would reopen the landing and clear its gates. So the lane that merged runs it
    without one, as it runs `complete` itself; resources are still taken by a claim only
    (B-jobrun-complete-not-claimed-after-merge)."""
    if not it.resources and _merged_by(log.read_all(), it.id) == log.agent_id:
        return None
    claim = (
        f" A job of it takes its resources by a claim: `ddflow claim {it.id} --no-worktree`, "
        f"which keeps the landing."
        if it.resources
        else ""
    )
    why = (
        f"{it.id} is merged ({it.merged_sha[:12]}) and awaits completion: `ddflow complete "
        f"{it.id}` needs no lease. Do not claim it with a tree: that reopens the landing and "
        f"clears its gates.{claim}"
    )
    return O.refused("job.started", why, id="")


def _record(
    log, cfg, st, item: str, command: str, pid: int, log_path: str, cwd: str, role: str = ""
) -> str:

    parts = (item, command, str(pid))
    minted = IDS.mint(cfg, st, "job", events=log.read_all, hash_parts=parts)
    jid = minted.id
    with transaction_state(log):
        minted = IDS.confirm(cfg, "job", minted, used=used_now(log), hash_parts=parts)
        log.append(
            "job.started",
            jid,
            {
                **IDS.key_field(minted),
                "item": item,
                "command": command,
                "pid": pid,
                "host": J.host(),
                "proc_start": J.proc_start(pid),
                "log": log_path,
                "cwd": cwd,
                **({"role": role} if role else {}),
            },
        )
    return jid


def _launched(repo: Path, item: str, command: str, where: Path) -> Path:
    """The local list of the jobs `job run` started for exactly this command and folder. The log
    records a command with its paths redacted, so it cannot say whether two were the same."""
    exact = digest.hasher(f"{where}\0{command}".encode()).hexdigest()[:16]
    return repo / JOB_LOG_DIR / f"{item}.{exact}.jobs"


def _repeat(st, item: str, ran: Path) -> O.Outcome | None:
    """The answer for a `job run` that repeats a job listed in ``ran``: one still running, or one
    that exited 0 within `REPEAT_WINDOW_S` of its start. A job that failed, was killed or was
    ended by hand is no repeat."""
    ids: list[str] = []
    with suppress(OSError, UnicodeDecodeError):  # no list, or one nobody can read: no repeat
        ids = ran.read_text(encoding="utf-8").split()
    same = [(st.jobs[i], J.status(st.jobs[i])) for i in reversed(ids) if i in st.jobs]
    # A running copy answers first; else only the newest counts, so that an older success
    # never hides a newer failure.
    running = [(job, s) for job, s in same if s.state == "running"]
    for job, s in running[:1] or same[:1]:
        if s.state != "running" and not (s.state == "exited" and s.exit_code == 0):
            continue
        ago = int(clock.age_s(job.started_at))
        if s.state == "exited" and ago >= REPEAT_WINDOW_S:
            continue
        now = "is running" if s.state == "running" else "exited 0"
        said = (
            f"job {job.id} already {now}: the same command for {item}, started {ago}s ago. "
            f"nothing was started; its log is {job.log}. For a second copy: `job run --again` "
            f"(MCP `again: true`)."
        )
        return O.ok(
            "job.started",
            id=job.id,
            pid=job.pid,
            log=job.log,
            cwd=job.cwd,
            unit=J.unit_of(job.log),
            already=said,
        )
    return None


def _launch(cfg, owner: str, item: str, command: str, where: Path, out: Path, resume: str):
    """Start `command` detached in the scope `[lanes].job_unit` plans (its own cgroup, so a
    restart of the unit hosting the agents leaves it running), or the plain setsid launch where
    that is off or unavailable. Returns (pid, plan); raises RuntimeError when `required` cannot."""
    plan = UNIT.plan(cfg, owner=owner, item=item, resume=resume or f"ddflow job list (item {item})")
    return J.launch(command, where, out, plan), plan


def job_run(
    repo: Path,
    item: str,
    command: str,
    *,
    log_file: str = "",
    cwd: str = "",
    agent: str = "",
    resume: str = "",
    again: bool = False,
) -> O.Outcome:
    """Launch `command` for `item`, detached, and record it.

    The same command again, while the first job runs or right after it exited 0, answers with
    that job (`already`) and starts nothing; `again` starts a second copy.

    Runs in the item's worktree when it has one (that is where its code is), else the
    repository. Detached into its own session and, where systemd can run one, its own
    systemd user scope (`[lanes].job_unit`): it outlives the agent and the MCP server, and a
    restart of the unit hosting them; it does NOT outlive a reboot or a stop of the user
    manager. Where no scope can run, the plain setsid launch stays inside the hosting cgroup
    and dies with that unit (docs/guide/workflow.md, "What a detached job survives").
    """

    log, cfg, st = _load(repo, agent)
    it = st.items.get(item)
    if it is None or it.removed:
        return O.failed("job.started", f"no such item {item!r}", id="")
    refused = _not_held(log, cfg, it)
    if refused is not None:
        return refused
    if not command.strip():
        return O.failed("job.started", "a job needs a command", id="")
    where = Path(cwd) if cwd else (W.load_path(repo, it.worktree) if it.worktree else repo)
    if not where.is_dir():
        return O.failed("job.started", f"working directory {where} does not exist", id="")
    if why := FR.refused(command, cfg, agent=agent, cwd=where, log=log):
        return O.refused("job.started", why, id="")
    with fsio.file_lock(repo / JOB_LOG_DIR / f"{item}.run.lock", _RUN_LOCK_WAIT_S):
        _log, _cfg, st = _load(repo, agent)  # what a call that held the lock recorded
        ran = _launched(repo, item, command, where)
        if not again and (repeated := _repeat(st, item, ran)):
            return repeated
        # The log path is chosen BEFORE the id exists, so it is named for the item and a
        # stamp; the id then records it.
        # A token, not the time alone: two launches for one item in the same second shared a
        # log, truncating the first and interleaving both exit markers (roborev 835).
        out = Path(log_file) if log_file else repo / JOB_LOG_DIR / f"{item}-{clock.run_stamp()}.log"
        try:
            pid, plan = _launch(cfg, log.agent_id, item, command, where, out, resume)
        except RuntimeError as exc:
            return O.failed("job.started", str(exc), id="")
        jid = _record(log, cfg, st, item, command, pid, str(out), str(where))
        # The job runs and is recorded: a list that cannot be written must not report it as
        # failed, which would have the caller start it again.
        with suppress(OSError), ran.open("a", encoding="utf-8") as listed:
            listed.write(jid + "\n")
    return O.ok("job.started", id=jid, pid=pid, log=str(out), cwd=str(where), unit=plan.unit)


def job_detach(
    repo: Path,
    item: str,
    command: str,
    *,
    cwd: str = "",
    log_file: str = "",
    agent: str = "",
    resume: str = "",
    role: str = "",
) -> O.Outcome:
    """`ddflow review --detach` (and other long commands whose own guards already ran): launch
    `command` detached into its own session, streamed to a job log, and record it.

    Unlike `job_run` it does NOT require the caller's lease: a review runs over whichever
    tree holds the diff, and the review's own guards checked the item before this was called.
    The lease check is `job run`'s, because a job is where the resources are actually used; a
    detached review uses none the claim metre would."
    """
    log, cfg, st = _load(repo, agent)
    if not command.strip():
        return O.failed("job.started", "a job needs a command", id="")
    where = Path(cwd) if cwd else repo
    out = (
        Path(log_file)
        if log_file
        else repo / JOB_LOG_DIR / f"{item or 'review'}-{clock.run_stamp()}.log"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        pid, plan = _launch(cfg, log.agent_id, item, command, where, out, resume)
    except RuntimeError as exc:
        return O.failed("job.started", str(exc), id="")
    jid = _record(log, cfg, st, item, command, pid, str(out), str(where), role)
    return O.ok("job.started", id=jid, pid=pid, log=str(out), cwd=str(where), unit=plan.unit)


#: The most `review --detach` waits for the run it launched to show a verdict (B48e878f20c): it
#: returns as soon as the run STARTED reviewing, ENDED (an at-once refusal) or DIED; a run still
#: preparing (a large diff) at this bound is reported as such, and its log then holds the verdict.
DETACH_WATCH_S = 15.0
_DETACH_POLL_S = 0.2
#: Lines of the job log shown with an early end (the refusal itself, never the whole log).
_DETACH_TAIL_LINES = 12
#: Most bytes the started probe reads per poll: it reads only what the log GREW by since the last
#: poll (wherever the marker lands), so a large, growing log is never re-read in full.
_DETACH_READ_BYTES = 1024 * 1024


@dataclass(frozen=True)
class Watched:
    """What a detached run did while the launcher watched it.

    ``state``: ``started`` (its log shows the started marker), ``exited`` (its exit mark, with
    ``code``), ``died`` (gone without an exit mark: killed, never a success) or ``waiting``
    (still preparing when the bound passed)."""

    state: str
    code: int | None = None
    waited_s: float = 0.0


def watch_detached(
    pid: int,
    log: str,
    started: re.Pattern[str] | None = None,
    *,
    watch_s: float = DETACH_WATCH_S,
    clock: Clock = CLOCK,
    alive: Callable[[int], bool] = J.alive,
) -> Watched:
    """Watch a detached job until it shows a verdict, at most ``watch_s`` seconds (bounded: at
    most ``watch_s / poll`` checks). The clock and the liveness probe are ports, so a test
    drives the loop without waiting."""
    begin = clock.monotonic()
    scan = _Scan(log)
    while True:
        waited = clock.monotonic() - begin
        code = J.logged_exit(log)
        if code is not None:
            return Watched("exited", code, waited)
        if started is not None and scan.found(started):
            return Watched("started", None, waited)
        if not alive(pid):
            code = J.logged_exit(log)  # the mark may land between the two reads
            return (
                Watched("exited", code, waited)
                if code is not None
                else Watched("died", None, waited)
            )
        if waited >= watch_s:
            return Watched("waiting", None, waited)
        clock.sleep(_DETACH_POLL_S)


class _Scan:
    """Reads a growing log forward from where it stopped, carrying an unfinished last line, so a
    marker is found wherever it lands and each byte is read once."""

    def __init__(self, log: str) -> None:
        self.log, self.pos, self.carry = log, 0, ""

    def found(self, pattern: re.Pattern[str]) -> bool:
        try:
            with Path(self.log).open("rb") as f:
                f.seek(self.pos)
                chunk = f.read(_DETACH_READ_BYTES)
        except OSError:
            return False
        self.pos += len(chunk)
        text = self.carry + chunk.decode("utf-8", "replace")
        if pattern.search(text):  # the unfinished last line too: a marker not yet newline-ended
            return True
        _head, _sep, self.carry = text.rpartition("\n")  # keep it for a marker split across reads
        return False


def _read(log: str) -> str:
    try:
        return Path(log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def log_tail(log: str) -> str:
    """The last lines of a job log without the launcher's exit mark ("" when unreadable)."""
    lines = [ln for ln in _read(log).splitlines() if ln.strip() and not ln.startswith(J.EXIT_MARK)]
    return "\n".join(lines[-_DETACH_TAIL_LINES:])


def job_add(
    repo: Path, item: str, pid: int, *, command: str = "", log_file: str = "", agent: str = ""
) -> O.Outcome:
    """Register a process that was started some other way (a launcher script, torchrun)."""

    log, cfg, st = _load(repo, agent)
    it = st.items.get(item)
    if it is None or it.removed:
        return O.failed("job.started", f"no such item {item!r}", id="")
    refused = _not_held(log, cfg, it)
    if refused is not None:
        return refused
    if pid <= 0 or not J.alive(pid):
        return O.failed(
            "job.started",
            f"no running process {pid} on {J.host()}: register a job while it runs, so its "
            f"identity (pid + start time) can be recorded",
            id="",
        )
    jid = _record(log, cfg, st, item, command, pid, log_file, "")
    return O.ok("job.started", id=jid, pid=pid, log=log_file, cwd="")


def job_list(
    repo: Path, *, item: str = "", include_ended: bool = False, agent: str = ""
) -> O.Outcome:
    """Jobs with their LIVE status, newest first. Ended jobs only with `include_ended`."""
    _log, _cfg, st = _load(repo, agent)
    jobs = sorted(st.jobs.values(), key=lambda j: j.started_at, reverse=True)
    rows = [
        _row(j, st)
        for j in jobs
        if (not item or j.item == item) and (include_ended or not j.ended_at)
    ]
    data = {"jobs": rows}
    if not rows:
        return O.nothing("job.list", "no jobs" + (f" for {item}" if item else ""), **data)
    return O.ok("job.list", **data)


def _bulk_refusal(job: str, item: str, all_finished: bool, *, single: bool) -> O.Outcome | None:
    """The refusal for a `job end` that mixes one job with the bulk flags (or names neither);
    ``single`` is any of --exit-code / --note / --force, which describe ONE job."""
    bulk = bool(item or all_finished)
    if job and bulk:
        return O.refused("job.ended", "give a job id, or --item / --all-finished, not both", id=job)
    if item and all_finished:
        return O.refused("job.ended", "--item and --all-finished contradict: pick one", id="")
    if bulk and single:
        return O.refused(
            "job.ended",
            "--exit-code, --note and --force describe ONE job: each finished job is ended with "
            "its own recorded exit, and one on another host is never ended in bulk; end that job "
            "by id to override it",
            id="",
        )
    if not job and not bulk:
        return O.failed(
            "job.ended", "name a job to end, or pass --item <id> or --all-finished", id=""
        )
    return None


def job_end(
    repo: Path,
    job: str = "",
    *,
    exit_code: int | None = None,
    note: str = "",
    force: bool = False,
    item: str = "",
    all_finished: bool = False,
    agent: str = "",
) -> O.Outcome:
    """Record how a job ended. The exit code defaults to the one its log recorded.

    Refused while the process is still running: "ended" is a fact about the process,
    and recording it early is how a queue says a run finished that is still writing.

    With no ``job`` but ``item`` or ``all_finished``: every job whose process is over, of that
    item or of all (`job_end_finished`).
    """

    bad = _bulk_refusal(
        job, item, all_finished, single=exit_code is not None or bool(note) or force
    )
    if bad is not None:
        return bad
    if not job:
        return job_end_finished(repo, item=item, agent=agent)
    log, _cfg, st = _load(repo, agent)
    j = st.jobs.get(job)
    if j is None:
        return O.failed("job.ended", f"no such job {job!r}", id=job)
    if j.ended_at:
        return O.nothing("job.ended", f"{job} already ended", id=job)
    s = J.status(j)
    if s.state == "running":
        return O.refused(
            "job.ended",
            f"{job} is still running ({s.detail}). Stop it first, or wait.",
            id=job,
        )
    if s.state == "elsewhere" and not force:
        # "Could not look" is not "not running". Ended from another host, a run still
        # writing drops out of every brief and invites a restart (roborev 828).
        return O.refused(
            "job.ended",
            f"{job} runs on {j.host}, which cannot be checked from here. Check it there, "
            f"then pass force if it has really ended.",
            id=job,
        )
    code = exit_code if exit_code is not None else s.exit_code
    log.append("job.ended", job, {"exit_code": code, "note": note or s.detail})
    return O.ok("job.ended", id=job, exit_code=code)


def collect_finished(log, st, item: str = "") -> list[str]:
    """End every job whose process is over and whose end is determinable here (EXITED, or GONE: killed, with no exit recorded),
    for ``item`` or for all items; the ids ended. Never a running job, never one on another host
    (`status` says "elsewhere": it could not look). One append for the lot, not one per job."""
    ended: list[tuple[str, str, dict[str, Any]]] = []
    # `Job.started_at` is the `job.started` event's ISO-8601 string (records.Job: `str = ""`), never
    # a datetime or None, so the order is a plain string order.
    for j in sorted(st.jobs.values(), key=lambda x: x.started_at or ""):
        if j.ended_at or (item and j.item != item):
            continue
        s = J.status(j)
        if s.state in ("exited", "gone"):
            note = f"{s.detail} (collected)"
            ended.append(("job.ended", j.id, {"exit_code": s.exit_code, "note": note}))
    if ended:
        log.append_many(ended)
    return [subject for _kind, subject, _data in ended]


def collect_for_item(log, item: str) -> tuple[list[str], str]:
    """`collect_finished` for one item as it completes or is abandoned: (ids ended, why not).
    Never raises, because a job that cannot be checked must not make a finished item look
    unfinished; but a collection that could not run says so, it is not "no finished jobs"."""
    try:
        return collect_finished(log, view_state(log), item), ""
    except Exception as e:
        return [], f"finished jobs of {item} were not collected: {type(e).__name__}: {e}"


def job_end_finished(repo: Path, *, item: str = "", agent: str = "") -> O.Outcome:
    """`job end --all-finished` / `--item X`: record the end of every job that is over."""
    log, _cfg, st = _load(repo, agent)
    if item and item not in st.items:
        return O.failed("job.ended", f"no such item {item!r}", ended=[])
    ended = collect_finished(log, st, item)
    where = f" of {item}" if item else ""
    if not ended:
        return O.nothing("job.ended", f"no finished jobs{where} to end", ended=[])
    return O.ok("job.ended", ended=ended, count=len(ended))
