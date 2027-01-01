"""The end of a launched lane's run, as ONE record: ``lane.ended`` (XA-lane-end-record).

A lane that stops left no explanation: ``ddflow lanes`` printed "stopped (reason unknown)",
``ddflow metrics swarm`` had no dollars, and the stream's ``part.cost`` was read for the budget
stop and then thrown away. A lane supervisor now calls ``record`` once when the run ends and the
log keeps WHY: a class from the closed vocabulary below, the exit code and the descriptor's
meaning of it, the limit that fired and its reset text, the agent's session id, the usage totals
and the event counters.

Nothing is guessed (r-telemetry-unavailable-not-zero): a lane that reported no ``usage`` event, or
none with a readable cost, has ``cost_usd`` null, not 0; the same for ``tokens``. A run whose end
cannot be read (still running, an unknown state) is class ``unchecked``.

This module is pure apart from the ``append`` callable the caller hands ``record`` (the log's
``append(kind, subject, data)``); ``classify`` and ``build`` write nothing. The reader side
(``ended_by_lane``) is a fold over events for the ledger.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.lanes import NO_RESULT_DETAIL

EVENT = "lane.ended"

OK = "ok"
LAUNCH_FAILED = "launch_failed"  #: binary missing, key env unset: no process ran
REFUSED = "refused"  #: admission said no (budget, caps, capacity): no process ran
AUTH = "auth"
QUOTA_LIMIT = "quota_limit"
MODEL_UNAVAILABLE = "model_unavailable"
CRASH = "crash"
IDLE_TIMEOUT = "idle_timeout"
#: Nothing at all was observed within ``[lanes].run_start_s``, in every try: the lane failed.
STARTUP_HANG = "startup_hang"
LEASE_LOST = "lease_lost"
BUDGET_STOPPED = "budget_stopped"
PERMISSION_STALL = "permission_stall"
OPERATOR_STOPPED = "operator_stopped"
#: A full-access lane whose guard the client did not run: the supervisor stopped it (B478b52204e).
UNGUARDED = "unguarded"
TRANSIENT = (
    "transient"  #: exit 75 (EX_TEMPFAIL), a descriptor's transient code, or a recorded restart
)
NO_RESULT = "no_result"  #: exit 0 but no settled event: not a success (Bda514554ae)
UNCHECKED = "unchecked"  #: the end could not be read (still running, unknown state)
#: exit 0 with the item still unfinished: the lane ended its turn (a headless run does not resume on
#: a wakeup it scheduled, nor on a wait it handed to the harness). Not ok: the item is stranded.
UNFINISHED = "unfinished"

#: The closed vocabulary. ``no_result``, ``refused`` and ``unchecked`` extend the eleven of the
#: task: an exit 0 with no result is not ``ok`` (Bda514554ae), an admission refusal started
#: nothing (so it is not a ``launch_failed``), and a state that cannot be read is neither.
CLASSES = (
    OK,
    LAUNCH_FAILED,
    AUTH,
    QUOTA_LIMIT,
    MODEL_UNAVAILABLE,
    CRASH,
    IDLE_TIMEOUT,
    STARTUP_HANG,
    LEASE_LOST,
    BUDGET_STOPPED,
    PERMISSION_STALL,
    OPERATOR_STOPPED,
    UNGUARDED,
    NO_RESULT,
    REFUSED,
    UNCHECKED,
    TRANSIENT,
    UNFINISHED,
)

#: What each class means for the next move (``ddflow lanes advise``): the sentence and the call.
#: ``{lane}`` and ``{reset}`` are filled in; nothing here runs.
MOVES: dict[str, tuple[str, str]] = {
    OK: (
        "its run ended ok, with its item not open when it ended: confirm that with "
        "`ddflow show` (a record from before class `unfinished` existed, or from a run no "
        "supervisor judged, says ok too) before you resume or leave it",
        "ddflow lanes brief {lane}",
    ),
    UNFINISHED: (
        "it ended its turn with the item unfinished (a headless run does not resume on a wakeup "
        "it scheduled): resume it; its brief says never to end the turn before the item is done, "
        "and to wait with `ddflow wait`",
        "ddflow spawn resume {lane}",
    ),
    LAUNCH_FAILED: (
        "it never started (a binary or key is missing): fix that, then start it again",
        "ddflow lanes brief {lane}",
    ),
    REFUSED: (
        "admission refused the launch: change the budget, caps or capacity, or pick another route",
        "ddflow lanes brief {lane}",
    ),
    AUTH: (
        "the harness rejected its credentials: refresh the key, then resume",
        "ddflow lanes brief {lane}",
    ),
    QUOTA_LIMIT: (
        "it hit a usage limit{reset}: wait for the reset, then resume (or run the item on "
        "another family now)",
        "ddflow lanes brief {lane}",
    ),
    MODEL_UNAVAILABLE: (
        "its model or route is gone: retry the item on another model family",
        "ddflow lanes brief {lane}",
    ),
    CRASH: ("the process failed: read its log, then resume", "ddflow lanes brief {lane}"),
    IDLE_TIMEOUT: (
        "it went silent past the idle bound: resume it, or give the item to another lane",
        "ddflow lanes brief {lane}",
    ),
    STARTUP_HANG: (
        "it hung at startup in every try, so it did no work: read the evidence its end record names, "
        "then start it again or give the item to another client",
        "ddflow spawn status {lane}",
    ),
    UNGUARDED: (
        "nothing showed that its client runs ddflow's guard, so it was stopped: the end's detail says "
        "whether the client (its version, its hook settings) or an unusable mark file is the "
        "cause; it stops again until that is repaired. Give the item to another client meanwhile",
        "ddflow spawn status {lane}",
    ),
    LEASE_LOST: (
        "its lease lapsed while it ran: check its worktree, then claim the item again",
        "ddflow lanes brief {lane}",
    ),
    BUDGET_STOPPED: (
        "it was stopped at its budget: raise the cap on purpose or split the item, then resume",
        "ddflow lanes brief {lane}",
    ),
    PERMISSION_STALL: (
        "it stalled on a permission it was not given: grant or narrow it, then resume",
        "ddflow lanes brief {lane}",
    ),
    OPERATOR_STOPPED: (
        "an operator stopped it: resume only when that stop is lifted",
        "ddflow lanes brief {lane}",
    ),
    TRANSIENT: (
        "it ended on a transient cause (exit 75 or a recorded restart): its lease is released and "
        "the item is ready again, and the claim is not counted as a failure: resume it",
        "ddflow lanes brief {lane}",
    ),
    NO_RESULT: (
        "it exited 0 without a result: treat the run as unfinished and resume",
        "ddflow lanes brief {lane}",
    ),
    UNCHECKED: (
        "its end could not be read: check its worktree before anything else",
        "ddflow lanes brief {lane}",
    ),
}

#: Signals only the supervisor knows; each names the class it makes (first listed wins).
SIGNAL_ORDER = (
    ("refused", REFUSED),
    ("launch_failed", LAUNCH_FAILED),
    ("operator_stopped", OPERATOR_STOPPED),
    ("unguarded", UNGUARDED),
    ("budget_stopped", BUDGET_STOPPED),
    ("lease_lost", LEASE_LOST),
    ("permission_stall", PERMISSION_STALL),
    ("transient", TRANSIENT),
    ("startup_hang", STARTUP_HANG),
    ("idle_timeout", IDLE_TIMEOUT),
)
#: sysexits EX_TEMPFAIL: "temporary failure, try again". The convention Hermes uses to say "requeue
#: me, this was not a failure"; the knob ``[lanes].transient_exit_code`` changes it, 0 turns it off.
TRANSIENT_EXIT_CODE = 75
#: What a descriptor's ``[headless].exit_codes`` calls such an exit.
TRANSIENT_MEANING = "transient"
#: Not in ``SIGNAL_ORDER``: it decides nothing by itself, it only turns an ``ok`` into ``unfinished``.
UNFINISHED_SIGNAL = "unfinished"
SIGNALS = (*(s for s, _ in SIGNAL_ORDER), UNFINISHED_SIGNAL)


@dataclass(frozen=True)
class Usage:
    """Totals of a lane's ``usage`` events: ``cost_usd`` and ``tokens`` are None when no event
    carried a readable figure (unavailable, never 0)."""

    cost_usd: float | None = None
    tokens: dict[str, int] | None = None
    model_error: bool = False


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    f = float(v)
    return f if math.isfinite(f) and f >= 0 else None


def _matches(patterns: Iterable[str], text: str) -> bool:
    for p in patterns:
        try:
            if re.search(p, text, re.IGNORECASE):
                return True
        except re.error:
            continue  # a pattern that does not compile is skipped
    return False


#: The token parts a usage event may carry instead of a total. Claude's result line reports them
#: separately and additively: ``input_tokens`` excludes the cache reads and writes, so the total
#: the model processed is all four (the packaged claude rules name the cache ones cache_read and
#: cache_write).
#: opencode 2.x adds ``reasoning_tokens``, which is not part of its ``output``.
TOKEN_PARTS = ("input_tokens", "output_tokens", "reasoning_tokens", "cache_read", "cache_write")
#: Where a ``step_finish`` line of the opencode family keeps them (Kilo and 1.x also a total).
STEP_TOKEN_PATHS = {
    "tokens": "part.tokens.total",
    "input_tokens": "part.tokens.input",
    "output_tokens": "part.tokens.output",
    "reasoning_tokens": "part.tokens.reasoning",
    "cache_read": "part.tokens.cache.read",
    "cache_write": "part.tokens.cache.write",
}


def token_count(fields: Mapping[str, Any]) -> float | None:
    """A usage event's token count: its ``tokens`` total, else the sum of its readable
    ``TOKEN_PARTS`` (AA-lane-ended-token-parts), else None (unavailable, never 0)."""
    total = _num(fields.get("tokens"))
    if total is not None:
        return total
    parts = [p for p in (_num(fields.get(k)) for k in TOKEN_PARTS) if p is not None]
    return sum(parts) if parts else None


def usage_of(events: Iterable[Any], model_patterns: Iterable[str] = ()) -> Usage:
    """Fold a lane's canonical events: the sum of ``usage`` cost and tokens, and whether an
    ``error`` event reads like a missing model (``model_patterns``)."""
    cost: float | None = None
    tokens: int | None = None
    model_error = False
    patterns = tuple(model_patterns)
    for ev in events:
        name = getattr(ev, "event", "")
        fields = getattr(ev, "fields", None)
        fields = fields if isinstance(fields, Mapping) else {}
        if name == "usage":
            c, t = _num(fields.get("cost")), token_count(fields)
            if c is not None:
                cost = (cost or 0.0) + c
            if t is not None:
                tokens = (tokens or 0) + int(t)
        elif name == "error" and patterns:
            msg = fields.get("message")
            if isinstance(msg, str) and _matches(patterns, msg):
                model_error = True
    return Usage(cost, None if tokens is None else {"total": tokens}, model_error)


def classify(
    status: Any,
    *,
    usage: Usage | None = None,
    signals: Iterable[str] = (),
    transient_code: int = TRANSIENT_EXIT_CODE,
) -> str:
    """The class of a run that ended with ``status`` (a ``LaneStatus``).

    ``signals`` are what only the supervisor knows (``SIGNALS``: it refused, the launch failed,
    an operator stopped it, the budget stop fired, the lease was lost, a permission stalled it,
    the idle bound passed); one of them decides first, in ``SIGNAL_ORDER``. Otherwise the
    status speaks: a limit or a ``limit`` exit meaning is ``quota_limit``; an ``auth`` meaning,
    ``auth``; an error event that reads like a missing model, ``model_unavailable``; an exit with
    the descriptor's ``transient`` meaning or the code ``transient_code`` (75, never 0),
    ``transient``; exit 0 without a settled event, ``no_result``; exit 0, ``ok``, or ``unfinished`` when
    the supervisor saw the lane's item still open (the ``unfinished`` signal: it only ever replaces ``ok``); any other end, ``crash``. A state that is not an end, or an own exit whose code was not read, is ``unchecked``."""
    sig = set(signals)
    unknown = sig - set(SIGNALS)
    if unknown:
        raise ValueError(f"unknown end signal(s) {sorted(unknown)}: one of {', '.join(SIGNALS)}")
    for name, klass in SIGNAL_ORDER:
        if name in sig:
            return klass
    klass = _status_class(status, usage, transient_code)
    return UNFINISHED if klass == OK and UNFINISHED_SIGNAL in sig else klass


def _status_class(status: Any, usage: Usage | None, transient_code: int) -> str:
    """The class a run's own status speaks, once no supervisor signal decided it."""
    state = getattr(status, "state", "")
    if state not in ("exited", "failed", "stopped"):
        return UNCHECKED
    meaning = (getattr(status, "exit_meaning", "") or "").lower()
    if getattr(status, "limit", "") or meaning in ("limit", "quota", "quota_limit"):
        return QUOTA_LIMIT
    if meaning == "auth":
        return AUTH
    if (usage is not None and usage.model_error) or meaning in ("model", "model_unavailable"):
        return MODEL_UNAVAILABLE
    code = getattr(status, "exit_code", None)
    if meaning == TRANSIENT_MEANING or (transient_code and code == transient_code):
        return TRANSIENT
    if getattr(status, "detail", "") == NO_RESULT_DETAIL:
        return NO_RESULT
    if state == "exited" and code is None:
        return UNCHECKED  # it ended by itself but its exit code was not read
    if state == "exited" and code == 0:
        return OK
    return CRASH


def build(
    *,
    lane: str,
    item: str,
    status: Any,
    harness: str = "",
    model: str = "",
    route: str = "",
    usage: Usage | None = None,
    signals: Iterable[str] = (),
    detail: str = "",
    transient_code: int = TRANSIENT_EXIT_CODE,
) -> dict[str, Any]:
    """The ``lane.ended`` payload. Every field is always present; ``cost_usd``, ``tokens`` and
    ``exit_code`` are null when unavailable (never 0)."""
    use = usage or Usage()
    return {
        "lane": lane,
        "item": item,
        "harness": harness,
        "model": model,
        "route": route,
        "class": classify(status, usage=use, signals=signals, transient_code=transient_code),
        "exit_code": getattr(status, "exit_code", None),
        "exit_meaning": getattr(status, "exit_meaning", "") or "",
        "limit": getattr(status, "limit", "") or "",
        "reset": getattr(status, "reset", "") or "",
        "session": getattr(status, "session", "") or "",
        "tokens": use.tokens,
        "cost_usd": use.cost_usd,
        "events": int(getattr(status, "events", 0) or 0),
        "skipped": int(getattr(status, "skipped", 0) or 0),
        "dropped": int(getattr(status, "dropped", 0) or 0),
        "detail": detail or getattr(status, "detail", "") or "",
    }


def append_retrying(
    append: Callable[[str, str, dict[str, Any]], Any],
    kind: str,
    subject: str,
    data: dict[str, Any],
    *,
    attempts: int = 5,
    backoff_s: float = 1.0,
    sleep: Callable[[float], Any] = CLOCK.sleep,
) -> None:
    """``append(kind, subject, data)``, tried again after a lock timeout (``TimeoutError``, which
    the log's ``AppendLockTimeout`` is) with a doubling pause; the last timeout is raised."""
    pause = backoff_s
    for n in range(1, max(1, attempts) + 1):
        try:
            append(kind, subject, data)
            return
        except TimeoutError:
            if n >= max(1, attempts):
                raise
            sleep(pause)
            pause = min(pause * 2, backoff_s * 8)  # doubles, never past eight first pauses


def record(
    append: Callable[[str, str, dict[str, Any]], Any],
    cfg: Any,
    *,
    lane: str,
    item: str,
    status: Any,
    sleep: Callable[[float], Any] = CLOCK.sleep,
    **kw: Any,
) -> dict[str, Any] | None:
    """Write the ONE ``lane.ended`` event of a run through ``append(kind, subject, data)`` (the
    log's), the subject being the item so ``ddflow metrics swarm`` finds the cost. Returns the
    payload, or None when ``[lanes] end_record`` is off (nothing is written)."""
    if not cfg.lanes.end_record:
        return None
    data = build(
        lane=lane,
        item=item,
        status=status,
        transient_code=int(cfg.lanes.transient_exit_code),
        **kw,
    )
    append_retrying(
        append, EVENT, item, data, sleep=sleep,
        attempts=int(cfg.lanes.end_append_attempts),
        backoff_s=float(cfg.lanes.end_append_backoff_s),
    )  # fmt: skip
    return data


def _end_payload(e: Any) -> tuple[str, dict[str, Any]] | None:
    """A canonical lane/data payload from a well-formed end event, else None."""
    if e.kind != EVENT or not isinstance(e.data, dict):
        return None
    lane = e.data.get("lane")
    if not isinstance(lane, str) or not lane or e.data.get("class") not in CLASSES:
        return None
    return lane, e.data


def ended_by_lane(events: Iterable[Any]) -> dict[str, tuple[str, dict[str, Any]]]:
    """lane -> (ts, payload) of its NEWEST ``lane.ended`` event, for the ledger."""
    out: dict[str, tuple[str, dict[str, Any]]] = {}
    for e in events:
        got = _end_payload(e)
        if got is not None and e.ts >= out.get(got[0], ("", {}))[0]:
            out[got[0]] = (e.ts, got[1])
    return out


def ends_by_lane_item(events: Iterable[Any]) -> dict[str, dict[str, tuple[str, dict[str, Any]]]]:
    """lane -> item -> that item's newest typed end record. Keeping the candidate per item stops
    a delayed end for an older item from shadowing the current item's attributable end record."""
    out: dict[str, dict[str, tuple[str, dict[str, Any]]]] = {}
    for e in events:
        got = _end_payload(e)
        if got is None:
            continue
        lane, data = got
        item = data.get("item") if isinstance(data.get("item"), str) else ""
        if e.ts >= out.setdefault(lane, {}).get(item, ("", {}))[0]:
            out[lane][item] = (e.ts, data)
    return out


def move_for(klass: str, lane: str, reset: str = "") -> tuple[str, str]:
    """(sentence, command) for ``klass``; ``reset`` is the limit's reset text, if any."""
    text, cmd = MOVES.get(klass, MOVES[UNCHECKED])
    at = f" (resets {reset})" if reset else ""
    return text.format(lane=lane, reset=at), cmd.format(lane=lane)


def rows(events: Iterable[Any], limit: int = 0) -> list[dict[str, Any]]:
    """The ``lane.ended`` records, newest first (``limit`` 0 = all), as plain rows for
    ``ddflow lanes ended``; each row carries its ``ts``. A payload that is not a dict of the
    expected shape is skipped, never guessed at."""
    out = []
    for e in sorted((e for e in events if e.kind == EVENT), key=lambda e: e.ts, reverse=True):
        d = e.data if isinstance(e.data, dict) else {}
        if not isinstance(d.get("lane"), str) or not d["lane"] or d.get("class") not in CLASSES:
            continue
        out.append(
            {
                "ts": e.ts,
                "lane": str(d["lane"]),
                "item": str(d.get("item") or e.subject or ""),
                "harness": str(d.get("harness") or ""),
                "model": str(d.get("model") or ""),
                "route": str(d.get("route") or ""),
                "class": d["class"],
                "exit_code": d.get("exit_code"),
                "exit_meaning": str(d.get("exit_meaning") or ""),
                "limit": str(d.get("limit") or ""),
                "reset": str(d.get("reset") or ""),
                "session": str(d.get("session") or ""),
                "tokens": d.get("tokens") if isinstance(d.get("tokens"), dict) else None,
                "cost_usd": _num(d.get("cost_usd")),
                "events": d.get("events", 0),
                "skipped": d.get("skipped", 0),
                "dropped": d.get("dropped", 0),
            }
        )
    return out[:limit] if limit > 0 else out
