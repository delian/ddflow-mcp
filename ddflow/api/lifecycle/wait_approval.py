"""The wait loop's shared plumbing (bounded waits, lease keepalive) and the
`wait --approval` / `wait --job` verdicts + polling loops (DX-wait-approval,
DX-review-detach).

Kept out of `wait.py` so that module does not grow back toward the monolith
(`tests/test_lifecycle_layout.py` counts it under 600 lines). `wait` imports the shared
helpers and `_wait_approval` / `_wait_job` HERE; this module imports nothing back from
`wait`, so the edge is one-way.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...core.clock import WAIT_MAX_S
from ...core.clock import epoch as _epoch
from ...core.defaults import DEFAULT_WAIT_TIMEOUT_S
from ...core.handlers.asks import (
    ANSWERED,
    APPROVAL,
    APPROVED,
    EXPIRED,
    QUESTION,
    SUPERSEDED,
    WITHDRAWN,
    asks_of,
    same_command_request,
    status,
)
from ...services import jobs as J
from ...services import leasekeep as LK
from ...services import waits as WT
from .._base import _load
from ..approvals_question import read_command
from . import wait_question as WQ


def _note_cap(say, capped: bool, token: str, cap: float = WAIT_MAX_S) -> None:
    """Tell the caller its wait was shortened to the cap, and the resume token that makes
    the advice actionable: this line is what a text-mode caller reads, while `wake.token`
    is all a ``--json`` caller gets (B16e0083f21)."""
    if capped:
        say(f"waiting at most {cap}s at a time; resume with the token {token} to wait longer")


def _call_cap(cfg) -> float:
    """The longest one `wait` call blocks: `[wait].max_call_seconds` (the economy bound the
    agent re-calls at, D-TE-Q3) within `[lease].wait_cap_s` (the hard ceiling below the
    client's idle abort). Whichever is shorter wins."""
    return min(float(cfg.wait.max_call_seconds), float(cfg.lease.wait_cap_s))


def _bounded(
    timeout_s: float | None, max_s: float | None, cap: float = WAIT_MAX_S
) -> tuple[float, bool]:
    """(seconds to wait, which a text-mode caller reads cutting the cap). ``max_s`` is the
    caller's own bound and is honoured whole: it is the wait's length when no ``timeout_s``
    is given (B-wait-lease-max-s-ignored), and it can lengthen or shorten the call. ``cap``
    is the DEFAULT one-call bound (`[wait].max_call_seconds`, D-TE-Q3) applied only when the
    caller does not name ``max_s``: a default wait never outlives it, so a 5-minute
    subagent prompt cache stays warm and the waiter's heartbeat rides on the next call."""
    if timeout_s is None:
        timeout = DEFAULT_WAIT_TIMEOUT_S if max_s is None else float(max_s)
    else:
        timeout = float(timeout_s)
    if max_s is not None:
        return min(timeout, float(max_s)), False  # negative: refused by the caller
    return min(timeout, float(cap)), timeout > cap


def _keep_alive(log, cfg, st):
    """A tick renewing every live lease the waiter holds once per `[lease].heartbeat_s`; a
    no-op when it holds none or `[lease].renew_long_commands` is off."""
    tick, every = LK.for_holder(log, cfg, st)
    if tick is None:
        return lambda: None
    last = [CLOCK.monotonic()]

    def paced() -> None:
        if CLOCK.monotonic() - last[0] >= every:
            last[0] = CLOCK.monotonic()
            tick()

    return paced


def _timed_load(repo: Path, agent: str, timer, began: float | None):
    """``(log, cfg, st)`` as `_load` gives them, how long that took, and when the wait began: at
    ``began``, else now, before the load. On a long log it takes longer than many a wait."""
    before = timer.monotonic()
    loaded = _load(repo, agent)
    return loaded, timer.monotonic() - before, before if began is None else began


def _poll(
    held, cost: float, deadline: float, poll: float, keep_alive, repo: Path, agent: str, timer,
    wake_check=None,
):  # fmt: skip
    """Yield a FRESH ``(cfg, st)`` each time the event log changes or the re-check cadence
    is up, until the deadline passes. A load that cannot end by then is not begun
    (B-wait-outlasts-its-timeout): what ``held``, the last load, says NOW is judged again, since a
    job can end and a lease run out without an event. ``cost``: how long the last load took. Exhaustion means the caller should stop: either the
    deadline passed or ``wake_check`` (run EVERY cycle, unthrottled) turned truthy.

    Shared by the item wait and the approval wait: the sleep-keepalive-fingerprint-reload
    skeleton is one loop, not two copies (the architecture guard counts duplicates).
    ``timer`` is the `Clock` (tests patch the `time` functions it reads to skew it).
    """
    seen = None  # the first pass always re-judges: whatever landed since the load above
    checked = timer.monotonic()
    while True:
        left = deadline - timer.monotonic()
        if left <= 0:
            return
        timer.sleep(min(poll, left))
        keep_alive()
        if wake_check is not None and wake_check():
            return
        # Fingerprint BEFORE the read, never after: see `EventLog.mark`.
        ext = held[0].mark(clock=False)
        if ext == seen and timer.monotonic() - checked < WT.RECHECK_S:
            continue
        if timer.monotonic() + cost > deadline:
            yield held[1:]
            continue
        seen = ext
        held, cost, checked = _timed_load(repo, agent, timer, None)
        yield held[1:]


def _judge_approval(st, ask_id: str, now: float) -> dict[str, Any]:
    """`wait --approval`'s verdict: the one thing another agent's progress CAN end.

    Pending means waiting can help (the person may answer): blocked. Answered and approved
    means resume the gated command: ready. Denied, withdrawn, expired or unknown, is what no
    further waiting ends -- refused up front with the move that WOULD help. A superseded
    request leads to the answer that closed it and can never itself be spent.
    """
    out: dict[str, Any] = {"why": "", "waiting_on": [], "ready": [], "blocked": []}
    row = asks_of(st).get(ask_id)
    if row is None:
        return {**out, "status": "hopeless", "why": f"no such approval request {ask_id}"}
    if row["type"] != APPROVAL:  # a question has its own verdict: `wait_question._judge`
        return {**out, "status": "hopeless", "why": f"{ask_id} is not an approval request"}
    state = status(row, now)
    if state == SUPERSEDED:
        winner_id = row["superseded_by"]
        winner = asks_of(st).get(winner_id)
        if (
            winner is None
            or winner["state"] not in (ANSWERED, WITHDRAWN)
            or not same_command_request(row, winner)
        ):
            return {
                **out,
                "status": "hopeless",
                "why": f"{ask_id} was superseded by {winner_id}: no usable answer was recorded",
            }
        row, ask_id = winner, winner_id
        state = status(row, now)
    if state == ANSWERED:
        if row["outcome"] != APPROVED:
            return {
                **out,
                "status": "hopeless",
                "why": f"{ask_id} was denied by {row['answered_by']}",
            }
        if row["uses"] and row["used"] >= row["uses"]:
            return {
                **out,
                "status": "hopeless",
                "why": f"{ask_id} is spent ({row['used']} of {row['uses']} use(s))",
            }
        answered = _epoch(row["answered_at"], default=0.0)
        if row["use_ttl_s"] > 0 and now > answered + row["use_ttl_s"]:
            return {
                **out,
                "status": "hopeless",
                "why": (
                    f"{ask_id} was answered more than {row['use_ttl_s']}s ago: "
                    "request a new approval"
                ),
            }
        if row["policy"]:
            return {
                **out,
                "status": "hopeless",
                "why": f"{ask_id} was approved by policy: there is no operator approval to spend; "
                "re-run the gated command without --approval",
            }
        return {
            **out,
            "status": "ready",
            "ready": [ask_id],
            "why": f"{ask_id} is answered: re-run the gated command with --approval {ask_id}",
        }
    if state == WITHDRAWN:
        return {**out, "status": "hopeless", "why": f"{ask_id} was withdrawn"}
    if state == EXPIRED:
        return {**out, "status": "hopeless", "why": f"{ask_id} expired: file a new request"}
    return {
        **out,
        "status": "blocked",
        "why": f"{ask_id} is pending: the operator has not answered it yet",
        "waiting_on": [ask_id],
    }


def _approval_advice(v: dict[str, Any], ask_id: str, wait_s: int = 0) -> str:
    """What to do on an approval wait's end: resume the gated command, or stop. Nothing to
    claim -- the lane already holds its item and only needs the answer it asked for."""
    if v["status"] == "ready":
        winner = v["ready"][0]
        if winner != ask_id:
            return f"{ask_id} superseded by {winner}: re-run the gated command with --approval {winner}"
        return f"{ask_id} answered: re-run the gated command with --approval {ask_id}"
    if v["status"] == "hopeless":
        return f"not waiting: {v['why']}"
    return f"still pending: run `{read_command(ask_id, wait_s)}` again to keep waiting"


def _approval_outcome(
    v: dict[str, Any], data: dict[str, Any], waited: float, ask_id: str, wait_s: int = 0
) -> O.Outcome:
    """The Outcome of an approval wait: ready (exit 0), hopeless (exit 2, waiting cannot
    help), or still pending at the deadline (exit 2, naming the wait that would resume)."""
    if v["status"] == "ready":
        return O.ok("wait", **data)
    if v["status"] == "hopeless":
        return O.nothing("wait", f"Not waiting: {v['why']}", **data)
    return O.nothing(
        "wait",
        f"Still pending after {round(waited)}s: {v['why']} Run `{read_command(ask_id, wait_s)}` "
        "again to keep waiting.",
        **data,
    )


@contextlib.contextmanager
def _registered(repo: Path, me: str, why: str, left_s: float):
    """``me`` is in the wait register while it waits for the answer (Bfa891f2908), so that nobody
    takes it for a lane that is gone or that nothing wakes. It waits for no item: it holds no place
    in a line, and no holder is told of it."""
    w = WT.register(repo, WT.Waiter(me, reason=why, until=CLOCK.wall() + max(0.0, left_s)))
    try:
        yield
    finally:
        WT.unregister(w)


def _wait_approval(  # noqa: PLR0913, PLR0917 -- the facets `wait` forwards
    repo: Path,
    approval: str,
    item: str,
    phase: str,
    lease: str,
    globs,
    token: str,
    timeout_s: float | None,
    poll_s: float | None,
    max_s: float | None,
    agent: str,
    on_progress,
    began: float | None = None,
) -> O.Outcome:
    """Block the caller (a lane) until ``approval`` is answered, renewing its own leases all
    the while. Ready when the answer is ``approved`` (re-run the gated command with
    ``--approval ID`` and spend it), or, for a QUESTION, when a person answered it: the answer
    is handed over in ``answer``, once. Refused up front -- and never slept on -- when it is
    denied, withdrawn, expired or unknown, or when the deadline passes still pending.
    """

    def empty_v(v: dict[str, Any]) -> dict[str, Any]:
        return {
            "item": "",
            "phase": "",
            "approval": approval,
            "woke": v["status"] == "ready",
            "waitable": v["status"] != "hopeless",
            "ready": v["ready"],
            "waiting_on": v["waiting_on"],
            "freed_by": [],
            "blocked": v["blocked"],
            "waited_s": 0,
            "holders": [],
        }

    if item or phase or lease or globs or token:
        return O.failed(
            "wait",
            "approval is what to wait on instead of an item, phase, globs, lease or "
            "token: give one",
            **empty_v({"status": "blocked", "ready": [], "waiting_on": [], "blocked": []}),
        )
    held, cost, started = _timed_load(repo, agent, CLOCK, began)
    log, cfg, st = held
    timeout, _capped = _bounded(timeout_s, max_s, _call_cap(cfg))
    poll = WT.POLL_S if poll_s is None else float(poll_s)
    if timeout < 0 or poll <= 0:
        return O.failed(
            "wait",
            "timeout and max-s must be >= 0 and poll > 0 seconds",
            **empty_v({"status": "blocked", "ready": [], "waiting_on": [], "blocked": []}),
        )
    say = on_progress or (lambda _msg: None)
    me = log.agent_id
    asked = asks_of(st).get(approval) or {}
    question = asked.get("type") == QUESTION

    def judge(st) -> dict[str, Any]:
        now = CLOCK.wall()
        if question:
            return WQ._judge(st, cfg, asks_of(st)[approval], me, now)
        return _judge_approval(st, approval, now)

    def result(v: dict[str, Any], waited: float, freed: list[str]) -> O.Outcome:
        answer, advice = None, _approval_advice(v, approval, cfg.agent.ask_wait_s)
        if question:
            v, answer = WQ._deliver(log, v, approval, me)
            advice = WQ._advice(v, approval, WQ._item_of(asked), answer, cfg.agent.ask_wait_s)
        data = empty_v(v)
        data.update(
            waited_s=round(waited),
            freed_by=freed,
            wake={"reason": v["status"], "token": "", "messages": []},
            advice=advice,
            **({"answer": answer} if answer else {}),
        )
        if question and v["status"] == "blocked":
            return O.nothing("wait", f"After {round(waited)}s, {approval} is {advice}", **data)
        return _approval_outcome(v, data, waited, approval, cfg.agent.ask_wait_s)

    v = judge(st)
    if v["status"] != "blocked" or timeout == 0:
        return result(v, 0.0, [])

    deadline = started + timeout
    say(f"waiting (up to {round(timeout)}s): {v['why']}")
    # The lane's OWN leases stay alive while it waits on its approval (the same keepalive
    # the item-wait uses): hours of waiting must not lapse the very claim the answer is for.
    keep_alive = _keep_alive(log, cfg, st)
    with _registered(repo, me, v["why"], deadline - CLOCK.monotonic()):
        for _cfg, st in _poll(held, cost, deadline, poll, keep_alive, repo, agent, CLOCK):
            was = v
            v = judge(st)
            if v["status"] != "blocked":
                return result(v, CLOCK.monotonic() - started, [f"{approval}: {v['status']}"])
            if v["why"] != was["why"]:
                say(f"still waiting: {v['why']}")
    return result(v, CLOCK.monotonic() - started, [])  # the deadline passed still pending


def _round_recorded_after(st, it, started: str) -> bool:
    """Did the item record a review round at or after the job started?

    "Process over" is what a job reports, but it is not "round recorded": a detached
    review that was killed or crashed before recording is over too. The item's gates each
    keep the ``at`` of their LAST recorded round, so a round is recorded when the newest
    such ``at`` is at or after the job's ``started_at`` (the detached review records the
    round AFTER it is launched). ``it`` is the item the job reviews (``j.item``).
    """
    started_s = _epoch(started, default=0.0) if started else 0.0
    latest = max(
        (_epoch(getattr(g, "at", ""), default=0.0) for g in it.gates.values()), default=0.0
    )
    return latest > 0 and (started_s <= 0 or latest >= started_s)


def _judge_job(st, job_id: str, now: float) -> dict[str, Any]:
    """`wait --job`'s verdict: the one thing the job's OWN progress can end.

    A job that runs no review is ready as soon as it is over, whatever its exit code, which
    ``why`` names: a review round of its item says nothing about it, recorded or not
    (B-wait-job-misreports-plain-jobs). A detached review (`ddflow review --detach`) relaunches the review as a recorded job
    and returns that job's id as the handle. Running means waiting can help (the review
    is still going): blocked. Over ends the wait READY only if the review actually
    recorded its round at or after the job started (`_round_recorded_after`): a killed or
    crashed review is over too, and then the wait is refused (hopeless) with the move that
    WOULD fix it (re-run the review) rather than a READY that promises a round that is
    not there. Unknown, or running on another host (which this wait cannot poll), is what
    no further waiting ends: refused up front. A handle whose item has NO record to check
    -- a detached review of a commit or branch (``item`` empty), or an item since removed
    -- ends READY when the job is over: over is the only signal the handle itself carries,
    so `next_actions` points at the job's log instead of an item.
    ``now`` is unused; jobs hold no lease to age.
    """
    out: dict[str, Any] = {"why": "", "waiting_on": [], "ready": [], "blocked": []}
    j = st.jobs.get(job_id)
    if j is None:
        return {**out, "status": "hopeless", "why": f"no such job {job_id}"}
    s = J.status(j)
    if s.state == "running":
        return {
            **out,
            "status": "blocked",
            "why": f"{job_id} is still running ({s.detail})",
            "waiting_on": [job_id],
        }
    if s.state == "elsewhere":
        return {
            **out,
            "status": "hopeless",
            "why": f"{job_id} runs on {j.host}, which cannot be checked from here; "
            "wait there instead",
        }
    if j.item and j.role == J.REVIEW_ROLE and (it := st.items.get(j.item)) is not None:
        if _round_recorded_after(st, it, j.started_at):
            return {
                **out,
                "status": "ready",
                "ready": [job_id],
                "why": f"{job_id} is over ({s.detail}) and recorded its round",
            }
        return {
            **out,
            "status": "hopeless",
            "why": f"{job_id} is over ({s.detail}) but recorded no review round; re-run the review",
        }
    # A plain job, or a review with no item to check (of a commit/branch, or its item is
    # gone): the job being over is the best signal the handle itself can give.
    return {
        **out,
        "status": "ready",
        "ready": [job_id],
        "why": f"{job_id} is over ({s.detail})",
    }


def _job_actions(j) -> list[str]:
    """What to do once the job is over: read the round a detached review recorded, then act on
    its outcome (merge, or fix the findings); read the log of any other job."""
    if j.role != J.REVIEW_ROLE:
        return [f"read the job's output in its log: tail {j.log}"] if j.log else []
    if getattr(j, "item", ""):
        return [
            f"ddflow review show {j.item}",  # triage what the round recorded
            f"ddflow gate status {j.item}",  # the gate's outcome says merge or fix
        ]
    if getattr(j, "log", ""):
        return [f"read the review's recorded answer in its log: tail {j.log}"]
    return ["read the review's recorded answer"]


def _job_advice(v: dict[str, Any], job_id: str, j=None) -> str:
    """What to do on a job wait's end: read the recorded round (or how a plain job ``j``
    ended), or keep waiting. Nothing to claim -- the job already ran; only its result needs
    reading."""
    if v["status"] == "ready" and j is not None and j.role != J.REVIEW_ROLE:
        read = "read its output (see next_actions)" if j.log else "no log of it is recorded"
        return f"{v['why']}: {read}"
    if v["status"] == "ready":
        return f"{job_id} was recorded: read its round and act on it (see next_actions)"
    if v["status"] == "hopeless":
        return f"not waiting: {v['why']}"
    return f"still running: run `ddflow wait --job {job_id}` again to keep waiting"


def _job_outcome(v: dict[str, Any], data: dict[str, Any], waited: float, job_id: str) -> O.Outcome:
    """The Outcome of a job wait: ready (exit 0), hopeless (exit 2, waiting cannot help),
    or still running at the deadline (exit 2, naming the wait that would resume)."""
    if v["status"] == "ready":
        return O.ok("wait", **data)
    if v["status"] == "hopeless":
        return O.nothing("wait", f"Not waiting: {v['why']}", **data)
    return O.nothing(
        "wait",
        f"Still running after {round(waited)}s: {v['why']} Run `ddflow wait --job "
        f"{job_id}` again to keep waiting.",
        **data,
    )


def _wait_job(  # noqa: PLR0913, PLR0917 -- the facets `wait` forwards
    repo: Path,
    job: str,
    item: str,
    phase: str,
    lease: str,
    globs,
    token: str,
    timeout_s: float | None,
    poll_s: float | None,
    max_s: float | None,
    agent: str,
    on_progress,
    began: float | None = None,
) -> O.Outcome:
    """Block the caller (a lane) until ``job`` (a detached review's run handle, or any other
    recorded job) is over, renewing its own leases all the while. A review of an item is ready
    when it is over AND recorded a round since it started, with ``next_actions`` naming what to
    do with the round; any other job is ready when it is over, whatever its exit code, and
    ``next_actions`` points at its log. Refused up front, and never
    slept on, when the job is unknown or runs on another host, or when the deadline
    passes with it still running.
    """

    def empty_v(v: dict[str, Any]) -> dict[str, Any]:
        return {
            "item": "",
            "phase": "",
            "job": job,
            "woke": v["status"] == "ready",
            "waitable": v["status"] != "hopeless",
            "ready": v["ready"],
            "waiting_on": v["waiting_on"],
            "freed_by": [],
            "blocked": v["blocked"],
            "waited_s": 0,
            "holders": [],
            "next_actions": [],
        }

    if item or phase or lease or globs or token:
        return O.failed(
            "wait",
            "job is what to wait on instead of an item, phase, globs, lease or token: give one",
            **empty_v({"status": "blocked", "ready": [], "waiting_on": [], "blocked": []}),
        )
    held, cost, started = _timed_load(repo, agent, CLOCK, began)
    log, cfg, st = held
    timeout, _capped = _bounded(timeout_s, max_s, _call_cap(cfg))
    poll = WT.POLL_S if poll_s is None else float(poll_s)
    if timeout < 0 or poll <= 0:
        return O.failed(
            "wait",
            "timeout and max-s must be >= 0 and poll > 0 seconds",
            **empty_v({"status": "blocked", "ready": [], "waiting_on": [], "blocked": []}),
        )
    say = on_progress or (lambda _msg: None)

    def result(v: dict[str, Any], waited: float, freed: list[str]) -> O.Outcome:
        j = st.jobs.get(job)
        data = empty_v(v)
        data.update(
            waited_s=round(waited),
            freed_by=freed,
            wake={"reason": v["status"], "token": "", "messages": []},
            advice=_job_advice(v, job, j=j),
            # "read the round" is an action only once a round IS recorded: it is NOT
            # next_actions while the job is still running (blocked) or never recorded one
            # (hopeless), or the CLI would print "ddflow review show X" for a round that
            # does not yet exist.
            next_actions=_job_actions(j) if j is not None and v["status"] == "ready" else [],
        )
        return _job_outcome(v, data, waited, job)

    v = _judge_job(st, job, CLOCK.wall())
    if v["status"] != "blocked" or timeout == 0:
        return result(v, 0.0, [])

    deadline = started + timeout
    say(f"waiting (up to {round(timeout)}s): {v['why']}")
    # The lane's OWN leases stay alive while it waits on its review (the same keepalive
    # the item-wait uses): hours of waiting must not lapse the very claim the round covers.
    keep_alive = _keep_alive(log, cfg, st)
    for _cfg, st in _poll(held, cost, deadline, poll, keep_alive, repo, agent, CLOCK):
        was = v
        v = _judge_job(st, job, CLOCK.wall())
        if v["status"] != "blocked":
            return result(v, CLOCK.monotonic() - started, [f"{job}: {v['status']}"])
        if v["why"] != was["why"]:
            say(f"still waiting: {v['why']}")
    return result(v, CLOCK.monotonic() - started, [])  # the deadline passed still running
