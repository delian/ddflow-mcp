"""Tracked transports, cancellation, and endpoint probing.

Split out of ``ddflow/services/review.py``: the ``_Cancel`` hedge-cancellation
machinery, the HTTP client accessor ``_client``, and ``probe_endpoint``/``detect``.
"""

from __future__ import annotations

import contextlib
import json
import re
import threading
from collections.abc import Mapping
from typing import Any

from ...adapters.http import HttpClient, HttpConnectionError, HttpError, default_client
from ...adapters.reviewer_clients import empty_reason
from ...infra import proc as P
from ...infra.container import rewrite_localhost
from .model import WELL_KNOWN_ENDPOINTS


@contextlib.contextmanager
def _cancel_on_error(tokens):
    """On SIGTERM / Ctrl-C (or any error) end every request in flight before the pool's exit
    waits for its threads: a killed review hung for as long as the slowest reviewer
    (Bed9d75dd1c)."""
    try:
        yield
    except BaseException:
        for token in tokens.values():
            token.cancel()
        raise


class _Cancel:
    """What one hedged copy is blocked on, so the winning copy can stop it.

    A losing copy that is merely ignored keeps the server generating -- up to
    `max_tokens` of reasoning -- and keeps a thread the CLI must wait for before it can
    exit. So cancelling closes the thing it is blocked on: the socket of an HTTP
    reviewer (the server sees the disconnect and aborts the request), or the process
    group of a command reviewer. Things attached after cancellation are closed at once.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: list[Any] = []
        self.cancelled = False

    def attach(self, thing: Any) -> None:
        with self._lock:
            if not self.cancelled:
                self._held.append(thing)
                return
        _abort(thing)

    def cancel(self) -> None:
        with self._lock:
            self.cancelled = True
            held, self._held = self._held, []
        for thing in held:
            _abort(thing)


def _abort(thing: Any) -> None:
    try:
        if isinstance(thing, P.Popen):
            P.kill_group(thing)  # the shell AND the reviewer it started
        else:
            thing.abort()  # an HTTP connection handed over by the client (`on_connect`)
    except (OSError, ProcessLookupError):
        pass


#: The copy the current thread is running, if any: set by the review scheduler around
#: each `_chat`, read where a socket or process is created.
_running = threading.local()


def _attach_to_running(thing: Any) -> None:
    token = getattr(_running, "cancel", None)
    if token is not None:
        token.attach(thing)


def note_answer() -> None:
    """The reviewer this thread asked came back with something, whatever it is worth: a blank, cut
    off or unusable answer is a review that was paid for. A call that brought nothing is none: no
    connection, a server's refusal, a time limit before the first word, a command that failed and
    printed nothing. What a failing command prints counts, its own error message too: nothing here
    tells the two apart, and an approval in doubt stays spent."""
    if (answers := getattr(_running, "answers", None)) is not None:
        answers.append(1)


def note_cache(response: Any) -> None:
    """Keep what the gateway of this thread's request says of a cache: the plain verdict headers
    (`x-cache`, `cf-cache-status`, `x-...-cache-hit`), not a key or a tag. A response without headers
    says nothing."""
    headers: Mapping[str, str] = getattr(response, "headers", None) or {}
    _running.cache = ", ".join(
        f"{name.lower()} {re.sub(r'[^ -~]', '', value)[:40]}"
        for name, value in headers.items()
        if re.search(r"cache(?:-hit|-status)?$", name, re.I)
    )


def note_empty(seconds: float) -> str:
    """The reason of the empty answer this thread just got, kept for the record also when a retry
    makes it good."""
    why = empty_reason(getattr(_running, "body", None), seconds, getattr(_running, "cache", ""))
    if (kept := getattr(_running, "origin", None)) is not None:
        kept.setdefault("empties", []).append(why)
    return why


def note_reply(body: Any, reviewer: str) -> None:
    """Keep which reply this thread's review got, by the server's own id for it. An id is only its
    server's: the ``reviewer``'s name says which one (its address stays out of the log), and the
    creation time tells a small server's repeated short ids apart. A reply served from a cache
    carries both of the first one (Bf9a9fe4848); under another name the equal question shows it."""
    _running.body = body
    kept = getattr(_running, "replies", None)
    if kept is None or not isinstance(body, dict):
        return
    if rid := body.get("id") or body.get("responseId"):
        made = body.get("created")
        kept.append(f"{reviewer}:{rid}" + (f"@{made}" if made else ""))


def _client() -> HttpClient:
    """The HTTP client every reviewer call goes through (the `HttpClient` port's default
    adapter); a test swaps it for `FakeHttpClient`. Each call passes `on_connect=
    _attach_to_running`, so the winning hedged copy can cut a loser's socket."""
    return default_client()


def served_models(base_url: str, timeout_s: float = 4.0) -> list[str] | None:
    """Model ids served at ``base_url``: a list when that is KNOWN ([] when nothing listens
    there, or it lists none), ``None`` when it could not be told: it did not answer in time, it
    answered with a failing status (a server need not list its models to complete a chat), or
    what it sent is not a models document. A caller that refuses on "nothing serves this" must
    not refuse on ``None``.
    """

    url = rewrite_localhost(base_url).rstrip("/") + "/models"
    try:
        resp = _client().request("GET", url, timeout=timeout_s, on_connect=_attach_to_running)
    except HttpConnectionError as e:
        return None if e.timed_out else []  # nothing answered: late, or not at all
    except HttpError:
        return None  # something answered, and not with its models
    try:
        body = json.loads(resp.body.decode("utf-8", "replace"))
    except ValueError:
        return None
    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return None
    return [
        m["id"] for m in rows if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]
    ]


def probe_endpoint(base_url: str, timeout_s: float = 4.0) -> list[str]:
    """Model ids served at ``base_url``, or [] if nothing answers.

    Deliberately short-timeout and exception-swallowing: this runs against a list of
    candidate ports, and a closed port must cost milliseconds, not a stack trace.
    """

    return served_models(base_url, timeout_s) or []


def detect(
    endpoints: tuple[tuple[str, str], ...] = WELL_KNOWN_ENDPOINTS,
) -> list[tuple[str, str, list[str]]]:
    """(base_url, label, models) for every candidate endpoint that answers."""
    out = []
    for url, label in endpoints:
        models = probe_endpoint(url)
        if models:
            out.append((url, label, models))
    return out
