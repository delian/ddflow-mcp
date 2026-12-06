"""The pure half of the tmux lane backend (CP-backend-tmux): names, targets, argv and text checks.

Nothing here runs tmux or touches a file. A lane's session carries the LANE ID as its name, on a
private socket derived from the project (`socket_name`), so two projects never share a server and
no call reaches a person's own tmux. Targets use tmux's exact-match form (`=name`), so a lane id
that is a prefix of another never selects the wrong session.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from pathlib import Path

from ...adapters.digest import content_digest

SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
PREFIX = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")
#: The pane command waits for one Enter before it runs the lane: the log pipe is attached first,
#: so output before the attach is not lost (R-restart-resilience-2026-11-21).
GATE = 'IFS= read -r _go; exec "$@"'


def socket_name(prefix: str, repo: Path) -> str:
    """``<prefix>-<8 hex of the project path>``: one private server per project."""
    base = prefix if PREFIX.fullmatch(prefix) else "ddflow"
    return f"{base}-{content_digest(str(Path(repo).resolve()), 'sha256', length=8)}"


def session_for(lane: str) -> str:
    """The session name of ``lane`` ("" when the id cannot be a tmux session name)."""
    return lane if SESSION.fullmatch(lane or "") else ""


def session_target(session: str) -> str:
    return f"={session}"


def pane_target(session: str) -> str:
    return f"={session}:"


def handle(socket: str, session: str) -> str:
    """The foreign-id value (`tmux/target`): ``<socket>:<session>``."""
    return f"{socket}:{session}"


def new_session(
    session: str, *, columns: int, rows: int, cwd: str, command: Sequence[str]
) -> list[str]:
    """``new-session`` argv: detached, sized, printing the pane pid, the command behind the gate."""
    return [
        "new-session", "-d", "-s", session, "-x", str(columns), "-y", str(rows),
        "-c", cwd, "-P", "-F", "#{pane_pid}", "--", "sh", "-c", GATE, "sh", *command,
    ]  # fmt: skip


def pipe_log(session: str, log: str) -> list[str]:
    """``pipe-pane`` argv appending the pane's output to ``log``."""
    return ["pipe-pane", "-o", "-t", pane_target(session), f"cat >> {shlex.quote(log)}"]


def release(session: str) -> list[str]:
    return ["send-keys", "-t", pane_target(session), "Enter"]


def type_text(session: str, text: str) -> list[str]:
    """Literal text (`-l`): tmux reads none of it as a key name."""
    return ["send-keys", "-t", pane_target(session), "-l", "--", text]


def capture(session: str, lines: int) -> list[str]:
    return ["capture-pane", "-p", "-J", "-S", f"-{max(1, lines)}", "-t", pane_target(session)]


def has(session: str) -> list[str]:
    return ["has-session", "-t", session_target(session)]


def kill_session(session: str) -> list[str]:
    return ["kill-session", "-t", session_target(session)]


def steer_problem(text: str, max_bytes: int) -> str:
    """Why ``text`` may not be typed into a pane ("" when it may): one printable line, bounded.
    A control character (a tab included) or a newline would be a key press, not text."""
    if not text.strip():
        return "give the text to type into the lane"
    try:
        size = len(text.encode())
    except UnicodeEncodeError:
        return "the text is not valid UTF-8 (an unpaired surrogate cannot be typed)"
    if size > max_bytes:
        return f"the text is over {max_bytes} bytes (spawn.tmux_steer_max_bytes)"
    if "\n" in text or "\r" in text:
        return "give one line: a newline would submit part of it as a separate key press"
    if any(not c.isprintable() for c in text):
        return "the text holds a control character or a tab, which the pane would read as a key"
    return ""


def tidy(text: str) -> str:
    """The capture without the blank rows tmux pads a pane with (trailing spaces and lines)."""
    return "\n".join(ln.rstrip() for ln in text.rstrip().split("\n")).rstrip()
