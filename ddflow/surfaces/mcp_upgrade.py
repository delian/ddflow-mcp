"""The MCP server after ddflow was upgraded under it (bug B3f7d0f7bf3).

A stdio server is a long-lived process: one started before an upgrade keeps the code it
imported, and then refuses writes on version skew -- against a project the new code (the shell,
a sibling session) already moved on. `[mcp].on_upgrade` says what it does about that:

* ``notify`` (default): a skew refusal that staleness explains is answered with the one fix
  (reconnect the server) instead of "upgrade ddflow" -- the user already did -- and every other
  call carries a one-line note, once. Both need a NEWER INSTALLED package: when only the log is
  ahead, restarting would run the same code, so the refusal stays the plain skew refusal and
  no note is made. Reads keep working throughout.
* ``reexec``: after answering the current call, once nothing else is in flight or waiting on
  stdin, the process replaces itself with the installed code on the same stdio, carrying the
  connection's protocol, client and declared identity. Only when the installed package is newer
  than the running code and this process was not itself started by a re-exec at this version
  (else the exec would change nothing, and loop).
* ``off``: neither.

Everything here swallows its failures: a courtesy never turns a call into an error.

Code changed on disk WITHOUT a version change is `mcp_codeskew` (B57502a8f4d); it reuses the
`on_upgrade` and `stale_check_every_s` settings.
"""

from __future__ import annotations

import json
import os
import select
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import Config
from ..core.events import SkewRefused
from ..core.version import running as running_version
from .tools._common import _api

ON_UPGRADE = ("notify", "reexec", "off")
#: Carries the connection from the old process to the new one across the exec.
HANDOFF_ENV = "DDFLOW_MCP_HANDOFF"

RESTART_STEPS = (
    "To fix it, restart the MCP server: reconnect it in your client (Claude Code: /mcp, pick "
    "ddflow, Reconnect; otherwise restart the client or its MCP server), then retry. Reads "
    "still work, and the shell `ddflow` already runs the new code. Do not pass "
    "allow_older_version: nothing is wrong with the project."
)


def settings(repo: Path, fallback_every_s: float = 60.0) -> tuple[str, float]:
    """`[mcp].on_upgrade` and `[mcp].stale_check_every_s`, read per call; an unknown policy or
    an unreadable config is notify at the caller's fallback interval."""
    try:
        cfg = Config.load(repo)
    except Exception:
        return "notify", fallback_every_s
    mode = cfg.mcp.on_upgrade if cfg.mcp.on_upgrade in ON_UPGRADE else "notify"
    return mode, cfg.mcp.stale_check_every_s


def policy(repo: Path) -> str:
    return settings(repo)[0]


def facts(srv) -> dict[str, Any] | None:
    """`stale_server_facts` for this connection, None when current or unreadable."""
    try:
        return _api().stale_server_facts(srv.repo, agent=srv.agent)
    except Exception:
        return None


def note(f: dict[str, Any]) -> str:
    return (
        f"note: this ddflow MCP server is running {f['running']}, but {f['where']} is at "
        f"{f['newest']}: restart the server (reconnect the MCP server in your client) to pick "
        "up the upgrade."
    )


def can_reexec(f: dict[str, Any]) -> bool:
    """Would a re-exec change anything, and is it not the one this process came from?"""
    return bool(f.get("reexec")) and _handoff().get("from") != f["running"]


def refusal(srv, exc: Exception) -> dict[str, Any] | None:
    """The tool result for a skew refusal that staleness explains, else None (show it as it is).

    Unthrottled: it runs only on a refusal, which is rare and already slow."""
    if not isinstance(exc, SkewRefused):
        return None
    mode = policy(srv.repo)
    if mode == "off":
        return None
    f = facts(srv)
    if f is None or not f["reexec"]:
        return None  # nothing newer is installed: a restart would not help, the refusal is true
    again = mode == "reexec" and can_reexec(f)
    if again:
        srv.reexec_pending = True
        how = "This server is restarting onto the installed code; retry the call in a moment."
    else:
        how = RESTART_STEPS
    body = (
        f"REFUSED: this project's log has been worked on by ddflow {f['newest']} "
        f"({f['where']}), and this MCP server is still running {f['running']}: the server "
        f"is stale, not the install (ddflow >= {f['newest']} is needed, and is already "
        f"installed). Writing from here could drop what the newer one recorded. {how}"
    )
    meta = {"exit": 3, "restart_required": True, "running": f["running"], "newest": f["newest"]}
    return {"content": [{"type": "text", "text": body}], "isError": False, "_meta": meta}


#: connection -> (when its server was last looked at, what was said of it). Of the process, not of a
#: `Server`: behind the shim each request has a `Server` of its own.
_SAID: dict[str, tuple[float, str]] = {}
_SAYING = threading.Lock()


def footer(srv, fallback_every_s: float = 60.0) -> str:
    """What a tool result adds about an upgrade: a newer version, else this server's own state."""
    return _version_note(srv, fallback_every_s) or _server_note(srv, fallback_every_s)


def _server_row(srv) -> dict[str, Any] | None:
    return _api().upgrade_live.server_of(srv.repo, srv.connection)


def _server_note(srv, fallback_every_s: float) -> str:
    """Behind the shim: what `ddflow upgrade` says of this connection's server, when the agent has to
    be restarted for it (or for new tools). Each reason once; looked for at most every
    `[mcp].stale_check_every_s`, never with `on_upgrade` off."""
    if not srv.connection or srv.controller_client:
        return ""  # no shim; or a call in a process of its own, which cannot know what was said
    mode, every = settings(srv.repo, fallback_every_s)
    with _SAYING:  # requests run in threads: one of them takes the look that is due
        now = time.monotonic()  # in here: an earlier reading may lie before the other's look
        at, said = _SAID.get(srv.connection, (None, ""))
        if mode == "off" or (at is not None and now - at < every):
            return ""
        if at is None:
            _SAID.clear()  # a process serves one connection: nothing of another is kept
        _SAID[srv.connection] = (now, said)
    try:
        row = _server_row(srv)
        text = _api().upgrade_live.own_line(row) if row else ""
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError):
        return ""
    with _SAYING:  # ... and the first to find a reason says it
        if not text or text == _SAID.get(srv.connection, (now, ""))[1]:
            return ""
        _SAID[srv.connection] = (now, text)
    return f"note: {text}"


def _version_note(srv, fallback_every_s: float) -> str:
    """The periodic check (`[mcp].stale_check_every_s`) after a successful call, only when a
    newer package is installed: ``notify`` returns the note (once), ``reexec`` flags the server
    to replace itself (and says nothing), ``off`` does nothing."""
    if srv._stale_said or srv.reexec_pending:
        return ""
    mode, every = settings(srv.repo, fallback_every_s)
    now = time.monotonic()  # not the wall clock: a clock stepped back must not mute the note
    if now - srv._stale_checked_at < every:
        return ""
    srv._stale_checked_at = now
    try:
        f = facts(srv) if mode != "off" else None
        if f is None or not f["reexec"]:
            return ""  # nothing newer is installed: "restart" would be a dead end
        if mode == "reexec" and can_reexec(f):
            srv.reexec_pending = True
            return ""
        srv._stale_said = True
        return note(f)
    except Exception:
        return ""


# -- the re-exec ---------------------------------------------------------------------------


def _handoff() -> dict[str, Any]:
    try:
        data = json.loads(os.environ.get(HANDOFF_ENV, ""))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def adopt(srv) -> None:
    """In a process started by a re-exec: restore the connection the old one carried."""
    data = _handoff()
    if not data:
        return
    try:
        srv.protocol = data.get("protocol") or srv.protocol
        srv.client_info = dict(data.get("client_info") or {})
        srv.agent = data.get("agent") or srv.agent
    except Exception:
        pass


def called_from() -> Path | None:
    value = _handoff().get("called_from")
    return Path(value) if value else None


def execute(srv, replace: Callable[[str, list[str], dict[str, str]], None]) -> None:
    """Replace this process with the installed code, same stdio, through ``replace`` (the
    surface's `proc.replace_process`). Returns only when the exec could not happen (the server then carries on, and says so on stderr)."""
    state = {
        "from": running_version(),
        "protocol": srv.protocol,
        "client_info": srv.client_info,
        "agent": srv.agent,
        "called_from": str(srv.called_from) if srv.called_from else "",
    }
    env = dict(os.environ)
    env[HANDOFF_ENV] = json.dumps(state)
    argv = [sys.executable, "-P", "-m", "ddflow.surfaces.mcp", "--repo", str(srv.repo)]
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        replace(sys.executable, argv, env)
    except OSError as exc:
        srv.reexec_pending = False
        print(f"ddflow-mcp: re-exec failed ({exc}); staying on the running code", file=sys.stderr)


class StdinLines:
    """Lines from a file descriptor, read unbuffered beyond the line in hand, so that what the
    client has sent but this process has not read stays in the pipe across an exec (a buffered
    text stream's read-ahead would be lost). ``idle`` says nothing is waiting.

    A read-ahead thread may consume this iterator while the serving thread decides to exec.
    Two things keep a following request from being lost between that decision and the exec:
    waiting for input happens OUTSIDE ``read_lock`` (so the decision can take the lock), and
    reading, buffering and the ``handover`` mark happen INSIDE it, before the line leaves the
    buffer. A decider holding ``read_lock`` therefore sees either the bytes still in the pipe
    or a line already counted by the consumer; never a line taken but unaccounted for."""

    def __init__(self, fd: int = 0) -> None:
        self.fd = fd
        self.buf = bytearray()
        self.read_lock = threading.Lock()
        self._handover: Callable[[], None] | None = None

    def handover(self, mark: Callable[[], None]) -> None:
        """Call `mark` for each line while it is still in `buf`, i.e. before it is taken."""
        self._handover = mark

    def _readable(self, timeout: float | None) -> bool:
        """Wait up to `timeout` (None: forever) for input. `poll` has no FD_SETSIZE limit, so a
        descriptor past 1023 is waited on outside the lock like any other."""
        if timeout is not None:
            timeout = max(timeout, 0.0)  # a negative value would mean "forever" to poll
        if hasattr(select, "poll"):
            poller = select.poll()
            poller.register(self.fd, select.POLLIN | select.POLLHUP)
            return bool(poller.poll(None if timeout is None else int(timeout * 1000)))
        return bool(select.select([self.fd], [], [], timeout)[0])

    def idle(self) -> bool:
        if self.buf:
            return False
        try:
            return not self._readable(0)
        except (OSError, ValueError):
            return False

    def __iter__(self):
        while True:
            if b"\n" not in self.buf:
                try:
                    self._readable(None)  # blocks outside the lock
                except (OSError, ValueError):
                    return  # the descriptor is closed or invalid: that is the end of the input
            with self.read_lock:
                at = self.buf.find(b"\n")
                last = False
                if at >= 0:
                    line = bytes(self.buf[: at + 1])
                    self._mark()
                    del self.buf[: at + 1]
                else:
                    chunk = os.read(self.fd, 65536)
                    if chunk:
                        self.buf += chunk
                        continue
                    if not self.buf:
                        return
                    line, last = bytes(self.buf), True  # an unterminated final line
                    self._mark()
                    self.buf = bytearray()
            yield line.decode("utf-8", "replace")
            if last:
                return

    def _mark(self) -> None:
        if self._handover is not None:
            self._handover()


def stdio_lines():
    """The process's stdin as `StdinLines` when it is a real descriptor, else `sys.stdin`
    itself (a test's replacement stream has none, and never re-execs)."""
    try:
        return StdinLines(sys.stdin.fileno())
    except (OSError, ValueError, AttributeError):
        return sys.stdin
