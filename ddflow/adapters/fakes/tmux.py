"""`FakeTmux`: a scripted tmux server per socket, no process and no terminal.

It understands the commands the lane backend uses (new-session, has-session, send-keys,
capture-pane, pipe-pane, list-sessions, kill-session, kill-server) with the exit codes tmux gives
them, records every call in `calls`, and lets a test play the pane: `emit` prints a line into it,
`end` ends the pane's process (the session closes, as it does in tmux). Nothing is executed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from ..tmux import TmuxResult
from . import fake


@dataclass
class _Session:
    command: list[str]
    cwd: str
    pid: int
    lines: list[str] = field(default_factory=list)
    typing: str = ""
    pipe: str = ""
    released: bool = False


def _opts(args: Sequence[str], takes: frozenset[str]) -> tuple[dict[str, str], list[str]]:
    """Split ``args`` into flag values and positionals; ``--`` ends the flags."""
    opts: dict[str, str] = {}
    rest: list[str] = []
    it = iter(args)
    for a in it:
        if a == "--":
            rest.extend(it)
            break
        if a in takes:
            opts[a] = next(it, "")
        elif a.startswith("-") and len(a) > 1 and not rest:
            opts[a] = ""
        else:
            rest.append(a)
    return opts, rest


@fake
class FakeTmux:
    """A `Tmux` whose servers are dictionaries."""

    name = "fake-tmux"

    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.servers: dict[str, dict[str, _Session]] = {}
        self._pids = 4000

    # -- the port -----------------------------------------------------------------------------
    def run(self, socket: str, args: Sequence[str], *, timeout_s: float) -> TmuxResult:
        self.calls.append((socket, tuple(args)))
        if not self.available:
            return TmuxResult(127, err="'tmux' was not found", available=False)
        if not socket or not args:
            return TmuxResult(2, err="a socket name and a tmux command are required")
        name = "version" if args[0] == "-V" else args[0].replace("-", "_")
        handler = getattr(self, "_" + name, None)
        if handler is None:
            return TmuxResult(1, err=f"unknown command: {args[0]}")
        return handler(socket, list(args[1:]))

    # -- test helpers -------------------------------------------------------------------------
    def session(self, socket: str, name: str) -> _Session | None:
        return self.servers.get(socket, {}).get(name)

    def emit(self, socket: str, name: str, text: str) -> None:
        s = self.servers[socket][name]
        s.lines.extend(text.split("\n"))
        s.released = True

    def end(self, socket: str, name: str) -> None:
        self.servers.get(socket, {}).pop(name, None)

    # -- commands -----------------------------------------------------------------------------
    def _version(self, socket: str, a: list[str]) -> TmuxResult:
        return TmuxResult(0, "tmux fake\n")

    def _find(self, socket: str, target: str) -> _Session | None:
        name = target.lstrip("=").split(":", 1)[0]
        return self.servers.get(socket, {}).get(name)

    def _missing(self, target: str) -> TmuxResult:
        return TmuxResult(1, err=f"can't find session: {target.lstrip('=').split(':', 1)[0]}")

    def _new_session(self, socket: str, a: list[str]) -> TmuxResult:
        o, rest = _opts(a, frozenset({"-s", "-x", "-y", "-c", "-F"}))
        name = o.get("-s", "")
        if not name:
            return TmuxResult(1, err="a session name (-s) is required")
        server = self.servers.setdefault(socket, {})
        if name in server:
            return TmuxResult(1, err=f"duplicate session: {name}")
        self._pids += 1
        server[name] = _Session(rest, o.get("-c", ""), self._pids)
        return TmuxResult(0, f"{self._pids}\n" if "-P" in o else "")

    def _has_session(self, socket: str, a: list[str]) -> TmuxResult:
        o, _ = _opts(a, frozenset({"-t"}))
        return (
            TmuxResult(0) if self._find(socket, o.get("-t", "")) else self._missing(o.get("-t", ""))
        )

    def _list_sessions(self, socket: str, a: list[str]) -> TmuxResult:
        names = sorted(self.servers.get(socket, {}))
        if not names:
            return TmuxResult(1, err="no server running")
        return TmuxResult(0, "".join(f"{n}\n" for n in names))

    def _kill_session(self, socket: str, a: list[str]) -> TmuxResult:
        o, _ = _opts(a, frozenset({"-t"}))
        s = self._find(socket, o.get("-t", ""))
        if s is None:
            return self._missing(o.get("-t", ""))
        del self.servers[socket][o["-t"].lstrip("=").split(":", 1)[0]]
        return TmuxResult(0)

    def _kill_server(self, socket: str, a: list[str]) -> TmuxResult:
        if socket not in self.servers:
            return TmuxResult(1, err="no server running")
        del self.servers[socket]
        return TmuxResult(0)

    def _pipe_pane(self, socket: str, a: list[str]) -> TmuxResult:
        o, rest = _opts(a, frozenset({"-t"}))
        s = self._find(socket, o.get("-t", ""))
        if s is None:
            return self._missing(o.get("-t", ""))
        s.pipe = rest[0] if rest else ""
        return TmuxResult(0)

    def _send_keys(self, socket: str, a: list[str]) -> TmuxResult:
        o, rest = _opts(a, frozenset({"-t"}))
        s = self._find(socket, o.get("-t", ""))
        if s is None:
            return self._missing(o.get("-t", ""))
        if "-l" in o:
            s.typing += "".join(rest)
        else:
            for key in rest:
                if key == "Enter":
                    s.lines.append(s.typing)
                    s.typing = ""
                    s.released = True
                else:  # not a key this fake knows: tmux types it
                    s.typing += key
        return TmuxResult(0)

    def _capture_pane(self, socket: str, a: list[str]) -> TmuxResult:
        o, _ = _opts(a, frozenset({"-t", "-S", "-E"}))
        s = self._find(socket, o.get("-t", ""))
        if s is None:
            return self._missing(o.get("-t", ""))
        start = int(o.get("-S", "0") or 0)
        lines = s.lines[start:] if start < 0 else s.lines
        return TmuxResult(0, "".join(f"{ln}\n" for ln in lines))
