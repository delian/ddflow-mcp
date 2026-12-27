"""Announce a changed interface to the client (SU-announce).

After a hot swap (`mcpshim.swap`) whose worker digest changed, the shim tells the client its tool
list may be stale:

- legacy revisions: `notifications/tools/list_changed` (and `prompts/list_changed`, best effort)
  to the connection, when the client is not known to ignore it;
- 2026-07-28: the notification goes only on the `subscriptions/listen` streams that asked for that
  type (the server MUST NOT send an unrequested type); a modern client that never listened is sent
  nothing. A listen with `toolsListChanged: true` is itself a negotiated `honours` signal.

A client known to ignore `list_changed` is not announced to: the verdict is `hard` and the restart
notice (`mcpshim.notice`) is the way to say so. An UNKNOWN client is announced to, because that is
the only way to observe it. Bursts are debounced and coalesced (the client table's `debounce`:
Cline 300 ms / 2 s, opencode 100 ms) so a client that restarts its session on a notification gets one.

The capability is learned by `Observations` (D-soft-upgrade-capability): unknown -> honours after
ONE `tools/list` re-fetch within `observe_timeout_s` of the notification; unknown -> ignores only
after `silent_sessions` silent notifications in DIFFERENT sessions; a later re-fetch overrides. A
handshake probe is never a gate: its result is stored only as `probe-silent`, which counts for
nothing. A verified or source table row that applies to the client's version is never overwritten
by silence; the silent sessions are kept, and `ddflow doctor` tells of them (`mcpshim.observe`).

Stdlib only, no clock: every wait is a `threading.Timer`. The shim reaches this module through
`of(shim)` and `Announcer.intercept` (one call per client message); `swap` calls `on_swap`.
`Observations` takes any mutable mapping as its store: `clientstore.FileStore`
(`.ddflow/local/mcp-clients.json`) when `observe_cache_rows` > 0, so that sessions are told apart
across shim processes.
"""

from __future__ import annotations

import secrets
import threading
from collections.abc import MutableMapping
from typing import TYPE_CHECKING, Any

from . import clients as C
from . import clientstore as CS
from . import held as H
from .wire import log

if TYPE_CHECKING:
    from .shim import Shim

TOOLS = "notifications/tools/list_changed"
PROMPTS = "notifications/prompts/list_changed"
LISTEN = "subscriptions/listen"
ACK = "notifications/subscriptions/acknowledged"
SUB_ID = "io.modelcontextprotocol/subscriptionId"
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_INFO = "io.modelcontextprotocol/clientInfo"
PROBE_SILENT = "probe-silent"
MAX_SUBSCRIPTIONS = 8
DEFAULT_DEBOUNCE = (0.1, 1.0)


def debounce_for(info: Any) -> tuple[float, float]:
    """(quiet seconds, longest hold) for the client: its table row's, else the default. A client
    that restarts its session on a notification (Cline: 0.3 s / 2 s) wants one."""
    row = C.lookup(info)
    return row.debounce if row and row.debounce else DEFAULT_DEBOUNCE


class Observations:
    """What was seen of each client (by lower-cased name): the record's state machine."""

    def __init__(self, store: MutableMapping[str, Any] | None = None, *, silent_sessions: int = 2):
        self.store: MutableMapping[str, Any] = {} if store is None else store
        self.need = max(1, int(silent_sessions))
        self.lock = threading.Lock()

    @staticmethod
    def key(info: Any) -> str:
        """Name AND version: a new version of a client is learned afresh."""
        return CS.key_of(info)

    def raw(self, info: Any) -> dict[str, Any]:
        return dict(self.store.get(self.key(info)) or {})

    def state(self, info: Any) -> str | None:
        """`honours`, `ignores`, or None (nothing learned: `probe-silent` is not a verdict)."""
        s = self.raw(info).get("state")
        return s if s in (C.HONOURS, C.IGNORES) else None

    def _update(self, info: Any, change: Any) -> None:
        """`change(current row)` -> the new row (or None to leave it), atomically when the store
        can (`FileStore.mutate`: under its lock, so two sessions' silences both count)."""
        key = self.key(info)
        if not key:
            return
        if isinstance(self.store, CS.FileStore):
            self.store.mutate(key, change)
        elif (new := change(dict(self.store.get(key) or {}))) is not None:
            self.store[key] = new

    def refetched(self, info: Any) -> None:
        """A `tools/list` followed the notification: honours, overriding silence."""
        with self.lock:
            self._update(
                info, lambda cur: {**cur, "state": C.HONOURS, "basis": "observed", "sessions": []}
            )

    def listen(self, info: Any) -> None:
        """The client subscribed: honours. Every session of it does, so this never clears the
        sessions in which it was told and stayed silent; only listing again does."""
        with self.lock:
            self._update(info, lambda cur: {**cur, "state": C.HONOURS, "basis": "listen"})

    def probe_silent(self, info: Any) -> None:
        """A handshake probe got nothing back: stored, but it never becomes a verdict."""
        with self.lock:
            self._update(
                info,
                lambda cur: (
                    {**cur, "state": PROBE_SILENT, "basis": "probe"}
                    if cur.get("state") in (None, PROBE_SILENT)
                    else None
                ),
            )

    def silent(self, info: Any, session: str) -> None:
        """A notification got no re-fetch. Ignores needs `need` distinct sessions. A client its
        table row vouches for never gets there: its silent sessions are kept, for doctor to tell."""
        vouched = C.vouched(info)
        if vouched:
            log("observation contradicts a verified table row; the row stands")

        def change(cur: dict[str, Any]) -> dict[str, Any] | None:
            honours = cur.get("state") == C.HONOURS
            if honours and not vouched:
                return None
            sessions = list(cur.get("sessions") or [])
            if session not in sessions:
                sessions.append(session)
            ign = len(sessions) >= self.need and not vouched
            return {
                **cur,
                "sessions": sessions,
                "state": C.IGNORES if ign else cur.get("state"),
                "basis": cur.get("basis") if honours else "observed",
            }

        with self.lock:
            self._update(info, change)


class Announcer:
    def __init__(self, shim: Shim):
        self.shim = shim
        lim = shim.lim
        self.window = float(lim.get("observe_timeout_s", 10.0))
        rows = int(lim.get("observe_cache_rows", 64))
        store = (  # 0 rows: nothing persisted, the sessions of this process only
            CS.FileStore(
                CS.path(shim.repo),
                max_rows=rows,
                max_age_days=int(lim.get("observe_cache_days", 90)),
            )
            if rows > 0
            else None
        )
        self.observations = Observations(
            store, silent_sessions=int(lim.get("observe_silent_sessions", 2))
        )
        self.session = secrets.token_hex(8)
        #: `capabilities.tools.listChanged` of the `initialize` or `server/discover` answer; None: not said.
        self.offered: bool | None = None
        self.lock = threading.RLock()
        self.modern = False
        self.info: dict[str, Any] = {}
        self.subs: dict[Any, dict[str, bool]] = {}
        self.quiet: threading.Timer | None = None
        self.cap: threading.Timer | None = None
        self.wait: threading.Timer | None = None  # the observation window
        self.watching = False  # a notification went out and no re-fetch has been seen
        self.unacknowledged = False  # the window passed in silence

    @property
    def enabled(self) -> bool:
        """`[mcp].announce_list_changed`, as the newest worker told it; but a client that was told at
        `initialize` that it would hear nothing hears nothing on this connection."""
        return self.offered is not False and bool(self.shim.lim.get("announce", 1))

    # -- the client's capability --------------------------------------------------------------

    def client_info(self) -> dict[str, Any]:
        return self.shim.client_info or self.info

    def listening_tools(self) -> bool:
        return any(s["tools"] for s in list(self.subs.values()))  # (another thread may add one)

    def capability(self) -> str:
        info = self.client_info()
        return C.capability(
            info, listen_optin=self.listening_tools(), observed=self.observations.state(info)
        )

    # -- what the client sends ----------------------------------------------------------------

    def intercept(self, msg: dict[str, Any]) -> bool:
        """Look at one client message; True when it was answered here (`subscriptions/listen`)."""
        method, params = msg.get("method"), msg.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        if isinstance(meta, dict) and META_VERSION in meta:
            self.modern = True
            if not self.info and isinstance(meta.get(META_INFO), dict):
                self.info = {k: v for k, v in meta[META_INFO].items() if isinstance(v, str)}
        if "id" in msg and method == "tools/list":
            self.refetch()
        elif "id" in msg and method == LISTEN:
            self.listen(msg["id"], params, isinstance(meta, dict) and META_VERSION in meta)
            return True
        elif "id" not in msg and method == "notifications/cancelled" and isinstance(params, dict):
            with self.lock:
                ended = self.subs.pop(params.get("requestId"), None)
            if ended is not None:
                H.listening(self.shim)
        return False

    def listen(self, cid: Any, params: Any, modern: bool) -> None:
        want = params.get("notifications") if isinstance(params, dict) else None
        if (
            not modern
            or not isinstance(want, dict)
            or (len(self.subs) >= MAX_SUBSCRIPTIONS and cid not in self.subs)
        ):
            self.shim.write(
                {
                    "jsonrpc": "2.0",
                    "id": cid,
                    "error": {"code": -32602, "message": "invalid subscriptions/listen"},
                }
            )
            return
        tools, prompts = (
            want.get("toolsListChanged") is True,
            want.get("promptsListChanged") is True,
        )
        agreed = {
            k: True
            for k, on in (("toolsListChanged", tools), ("promptsListChanged", prompts))
            if on
        }
        with self.lock:
            self.subs[cid] = {"tools": tools, "prompts": prompts}
        # the acknowledgement is the first message of the subscription; the request stays open
        self.shim.write(
            {
                "jsonrpc": "2.0",
                "method": ACK,
                "params": {"notifications": agreed, "_meta": {SUB_ID: cid}},
            }
        )
        H.listening(self.shim)
        if tools:
            self.observations.listen(self.client_info())

    def refetch(self) -> None:
        with self.lock:
            if not self.watching:
                return
            self.watching = False
            if self.wait is not None:
                self.wait.cancel()
                self.wait = None
            self.unacknowledged = False
        self.observations.refetched(self.client_info())

    # -- the announcement ---------------------------------------------------------------------

    def on_swap(self, result: dict[str, Any]) -> dict[str, Any]:
        """Announce a swap's change; returns what was decided (also stored in `result`)."""
        out: dict[str, Any] = {"announced": False}
        result["announce"] = out
        if not result.get("ok") or not result.get("digest_changed"):
            return out
        cap = self.capability()
        out["capability"] = cap
        if not self.enabled:
            out["reason"] = "disabled"
        elif cap == C.IGNORES:
            out.update(
                verdict="hard", restart_notice=True, reason="the client ignores list_changed"
            )
        elif self.modern and not self.subs:
            out.update(reason="the client did not open subscriptions/listen")
        else:
            out.update(announced=True, verdict="soft" if cap == C.HONOURS else "pending")
            self.request()
        return out

    def request(self) -> None:
        """Ask for a notification; the quiet timer restarts per request, the cap does not."""
        quiet, longest = debounce_for(self.client_info())
        with self.lock:
            if self.quiet is not None:
                self.quiet.cancel()
            self.quiet = threading.Timer(quiet, self.flush)
            self.quiet.daemon = True
            self.quiet.start()
            if self.cap is None:
                self.cap = threading.Timer(longest, self.flush)
                self.cap.daemon = True
                self.cap.start()

    def flush(self) -> None:
        with self.lock:
            for t in (self.quiet, self.cap):
                if t is not None and t is not threading.current_thread():
                    t.cancel()
            if self.quiet is None and self.cap is None:
                return  # the other timer already flushed this burst
            self.quiet = self.cap = None
            if self.enabled and self.send():  # (it may have ended since it was asked for)
                if self.wait is not None:
                    self.wait.cancel()  # a window left by the previous notification
                self.watching, self.unacknowledged = True, False
                self.wait = threading.Timer(self.window, self.silent)
                self.wait.daemon = True
                self.wait.start()

    def send(self) -> bool:
        """Tell the client; whether it was told of the tools, so that it is expected to list them."""
        w = self.shim.write
        if self.modern:
            for cid, s in list(self.subs.items()):
                for method, on in ((TOOLS, s["tools"]), (PROMPTS, s["prompts"])):
                    if on:
                        w({"jsonrpc": "2.0", "method": method, "params": {"_meta": {SUB_ID: cid}}})
            return self.listening_tools()
        w({"jsonrpc": "2.0", "method": TOOLS})
        w({"jsonrpc": "2.0", "method": PROMPTS})
        return True

    def silent(self) -> None:
        with self.lock:
            if not self.watching:
                return
            self.wait = None
            if self.modern and not self.listening_tools():
                self.watching = False
                return  # it ended its subscription: it need not list again
            self.unacknowledged = True  # `watching` stays: a later re-fetch still overrides
        self.observations.silent(self.client_info(), self.session)


_LOCK = threading.Lock()


def of(shim: Shim) -> Announcer:
    """The shim's announcer, made on first use (the shim stays small: it holds no field for it)."""
    with _LOCK:
        a = vars(shim).get("announcer")
        if a is None:
            a = vars(shim)["announcer"] = Announcer(shim)
        return a
