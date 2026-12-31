"""The racing of reviewers for `review` (split out of `runner.py`, r-small-files)."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from ...adapters.clock import DEFAULT as CLOCK
from ...core.redact import mask_secrets
from ...core.redact_errors import PatternError
from . import lens as LENS
from .engine import (
    DID_NOT_CONVERGE,
    TRUNCATED,
    _no_answer_in_time,
    parse,
)
from .model import (
    Reviewer,
)
from .transport import _Cancel, _cancel_on_error, _running

#: The most requests `max_concurrency = 0` puts in flight at once. A server queues what
#: it cannot run, so this bounds only threads and sockets, not what the server carries.
AUTO_CONCURRENCY_CEILING = 32


def _concurrency(rev: Reviewer, requests: int) -> int:
    """Requests in flight for a review of ``requests`` chunks: the cap, or one wave."""
    cap = int(rev.max_concurrency)
    if cap > 0:
        return cap
    return max(1, min(requests * max(1, int(rev.hedge)), AUTO_CONCURRENCY_CEILING))


def _bounded(
    rev: Reviewer, system: str, user: str, bound: float, token: _Cancel, tree: Path | None
) -> tuple[str, str]:
    """One request, cut at ``bound`` seconds by a hard cancel, not by the socket's read timeout
    alone: that one is renewed by every byte a loaded server trickles, so a request could
    outlive the bound it stated (bug B-review-chunk-overran-bound: 332 s past 1800 s). The
    cancel is one second late, so the read timeout still gets the first word."""
    fired = threading.Event()
    timer = threading.Timer(bound + 1.0, lambda: (fired.set(), token.cancel()))
    timer.daemon = True
    _running.cancel = token
    timer.start()
    try:
        # Resolved through the package so a monkeypatch of
        # `ddflow.services.review._chat` (test_prompts) is honoured: a static
        # import would bind engine._chat once at import time.
        _do_chat = sys.modules[__package__]._chat

        got = _do_chat(rev, system, user, bound, tree)
    finally:
        timer.cancel()
        _running.cancel = None
    if fired.is_set() and (got[1] or not got[0]):
        return "", _no_answer_in_time(bound) + " Cancelled at the wall-clock bound."
    return got


def _race(
    rev: Reviewer,
    system: str,
    users: list[str],
    started: float,
    *,
    on_settled: Callable[[int, tuple[str, str]], None] | None = None,
    on_tick: Callable[[list[int]], None] | None = None,
    tick_s: float = 0,
    tree: Path | None = None,
    secret_patterns: tuple[str, ...] = (),
    origin: dict[str, list[str]] | None = None,
) -> list[tuple[str, str]]:
    """(content, error) for every chunk: chunks in parallel, ``rev.hedge`` copies each.

    Up to ``_concurrency(rev, len(users))`` requests are in flight. Every chunk's first copy is
    queued before any chunk's second, so a narrow cap spends itself on coverage before
    speculation. A chunk is settled by its first copy to come back ON CONTRACT -- the
    others are cancelled (`_Cancel`) and any still queued never start -- or, if every
    copy failed, by its first failure, reported exactly as a sequential review would.

    ``on_settled(i, result)`` is called as each chunk settles, and ``on_tick(waiting)``
    -- with the indices of the chunks still unsettled -- every ``tick_s`` seconds while
    any are in flight. Both on THIS thread: the tick renews the caller's lease, and the
    event log's parse cache is not safe to touch from a worker (roborev 827). A review
    used to say nothing between its first line and its last for half an hour, and an
    agent watching a silent tool kills it (bug B9d8bd466c3); meanwhile the lease it
    held expired (bugs Bc6ec4fd40d, Bf0cccb8fb1). ``origin`` collects the digest
    of each request that was sent and each reply's id (`lens.question`).
    """

    if not users:  # `review` refuses an empty diff first; this is for any other caller
        return []
    hedge = max(1, int(rev.hedge))
    n = len(users)
    cap = _concurrency(rev, n)
    tokens = {(i, c): _Cancel() for i in range(n) for c in range(hedge)}
    settled: dict[int, tuple[str, str]] = {}
    first_failure: dict[int, tuple[str, str]] = {}
    left = dict.fromkeys(range(n), hedge)
    sent: set[int] = set()  # a chunk whose request never went out asked nobody anything

    def attempt(i: int, c: int) -> tuple[str, str] | None:
        if i in settled or tokens[(i, c)].cancelled:
            return None  # another copy won, or a queued twin was cancelled before it started
        remaining = rev.total_budget_s - (CLOCK.wall() - started)
        if remaining <= 0:
            return "", f"total budget {rev.total_budget_s}s exhausted before it started"
        _running.replies = (
            origin["replies"] if origin else None
        )  # where this thread's reply ids go (`note_reply`)
        _running.answers = origin.setdefault("answers", []) if origin else None  # `note_answer`
        _running.origin = origin  # `note_empty`
        sent.add(i)
        content, error = _bounded(
            rev, system, users[i], min(rev.timeout_s, remaining), tokens[(i, c)], tree
        )
        if error and secret_patterns:
            # HTTP providers and command wrappers can both echo credentials in errors.
            try:
                error, _count = mask_secrets(error, secret_patterns)
            except PatternError:
                error = "Reviewer error hidden because a session redaction pattern is invalid"
        return content, error

    order = [(i, c) for c in range(hedge) for i in range(n)]
    with ThreadPoolExecutor(max_workers=min(cap, len(order))) as pool, _cancel_on_error(tokens):
        futures = {pool.submit(attempt, i, c): (i, c) for i, c in order}
        pending = set(futures)
        next_tick = CLOCK.wall() + tick_s
        while pending:
            timeout = max(0.0, next_tick - CLOCK.wall()) if on_tick and tick_s > 0 else None
            done, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            for fut in done:
                i, c = futures[fut]
                got = fut.result()
                if got is None or i in settled:
                    continue
                left[i] -= 1
                if not _settled_by(i, c, got, left, settled, first_failure, tokens, hedge):
                    continue
                if on_settled:
                    on_settled(i, settled[i])
            next_tick = _ticked(on_tick, tick_s, next_tick, n, settled)
    if origin is not None:
        origin["questions"].extend(LENS.question(rev.model, system, users[i]) for i in sorted(sent))
    return [settled[i] for i in range(n)]


def _settled_by(
    i: int,
    c: int,
    got: tuple[str, str],
    left: dict[int, int],
    settled: dict[int, tuple[str, str]],
    first_failure: dict[int, tuple[str, str]],
    tokens: dict,
    hedge: int,
) -> bool:
    """Take copy ``c`` of chunk ``i``'s answer ``got``: True when it settles the chunk (recorded
    in ``settled``, its twins cancelled), False when the chunk waits on another copy (a failure
    is kept in ``first_failure`` for the end)."""
    content, err = got
    if not err and content and parse(content)[1]:
        settled[i] = got
        _cancel_twins(tokens, i, c, hedge)
    elif _retryable(err):
        # A chunk lost to its OWN size -- out of tokens, or no answer within the
        # bound -- is deterministic: a hedge copy is the SAME chunk with the SAME
        # budget and timeout, so it must fail identically. Cancel its twins instead
        # of running them: a queued one would otherwise start only after this one
        # timed out and spend the SAME timeout_s again, so a lost chunk would wait
        # hedge x timeout_s while the tick claimed "cut at timeout_s"
        # (B-review-chunk-timeout-not-enforced: chunks were still waiting at 3600s
        # on a 1800s timeout). `_retry_truncated` then halves it, which is the
        # sanctioned recovery, not an identical re-request.
        settled[i] = first_failure.get(i, got)
        _cancel_twins(tokens, i, c, hedge)
    elif left[i] == 0:
        settled[i] = first_failure.get(i, got)
    else:
        first_failure.setdefault(i, got)
        return False
    return True


def _ticked(on_tick, tick_s: float, next_tick: float, n: int, settled: dict) -> float:
    """The next tick time: when one is due, say which chunks of ``n`` are still unsettled."""
    if on_tick and tick_s > 0 and CLOCK.wall() >= next_tick:
        next_tick = CLOCK.wall() + tick_s
        waiting = [i for i in range(n) if i not in settled]
        if waiting:
            on_tick(waiting)
    return next_tick


def _cancel_twins(tokens: dict, i: int, c: int, hedge: int) -> None:
    """Cancel every copy of chunk ``i`` but the settled one ``c``; a queued twin then sees
    ``i in settled`` in `attempt` and never starts."""
    for other in range(hedge):
        if other != c:
            tokens[(i, other)].cancel()


def _retryable(err: str) -> bool:
    """A chunk lost to its own size: out of tokens, or no answer within the bound. Smaller
    pieces can fix either; an unreachable endpoint or a bad key they cannot."""
    return err.startswith((TRUNCATED, DID_NOT_CONVERGE))
