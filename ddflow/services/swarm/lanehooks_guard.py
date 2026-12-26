"""Did the lane's guard really load (B478b52204e)? The launch writes a hook or plugin into the lane's home;
only the client decides whether it runs it. opencode 2.x did not for weeks, and the lanes were still
reported as guarded.

The proof costs no change to the consented plugin text: the command every lane hook runs
(`lanehooks.check_argv`) first dates a MARK file in the lane's home. The supervisor sees the lane's tool
calls in its stream; a call the guard had to be asked about, with no mark a grace time later, means
that the guard did not run. The operator decided what follows (Q152da67124): a lane with full access
is stopped, any other goes on and is shown as not guarded.

Ports and adapters: one file's date (pathlib), laid through `infra.fsio`; the time and
what follows are the caller's."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...infra.fsio import atomic_write

#: The mark's file name, beside the lane hook manifest.
MARK = "guard-ran"
LOADED, NOT_LOADED = "loaded", "not loaded"
#: No mark, but none could be left either: its file is gone, or the lane's home is read-only.
UNPROVEN = "not proven"
#: The end signal and class of a full-access lane that is stopped for it (`lanes.ended`).
SIGNAL = "unguarded"
WHY = (
    "nothing shows that its guard ran: a tool call went by and ddflow's lane hook left no mark, so "
    "forbidden writes and commands may not have been refused before they ran"
)
_WHY = {
    NOT_LOADED: WHY,
    UNPROVEN: "it cannot be told whether its guard runs: the file where the guard leaves its mark, or "
    "the launch's record of the guard, is gone or damaged",
}


def why(guard: str) -> str:
    """Why a lane is not taken for guarded ("" when it is, or while that is not known)."""
    return _WHY.get(guard, "")


def mark_path(home: Path, dir_name: str) -> Path:
    return Path(home) / dir_name / MARK


def lay_mark(mark: Path) -> int:
    """At the launch: the mark's file, new, and its date (ns). It exists from the start, so the guard
    only has to date it anew, which a full disk does not prevent."""
    atomic_write(mark, "")
    return mark.stat().st_mtime_ns


def leave_mark(mark: Path) -> str:
    """One line of Python for the start of the check command: date the mark, never fail. A fixed old
    date, not now: with coarse file times "now" could be the date the launch gave it."""
    code = f"try:\n import os\n os.utime({str(mark)!r}, (0, 0))\nexcept OSError:\n pass"
    return f"exec({code!r}); "


def marked(mark: Path, laid: int | None) -> bool:
    """Whether the guard left its mark since the launch, which ``laid`` it (None: no record of that)."""
    try:
        return laid is not None and mark.stat().st_mtime_ns != laid
    except OSError:
        return False


def lines(guard: str) -> list[str]:
    """What `spawn status LANE` says of a lane's ``guard``: nothing while it is not known."""
    return [f"  guard {guard}" + (f": {why(guard)}" if why(guard) else "")] if guard else []


def flag(guard: str) -> str:
    """The end of the lane's row in the list."""
    return {NOT_LOADED: "  NOT GUARDED", UNPROVEN: "  GUARD NOT PROVEN"}.get(guard, "")


def _markable(mark: Path) -> bool:
    """Whether the guard could have left its mark: the same act, tried here."""
    try:
        there = mark.exists()
        if there:
            mark.touch()
        return there
    except OSError:
        return False


@dataclass
class Watch:
    """One run's question: was the guard asked? ``grace_s`` is how long the mark may take after such a
    call (`[lanes].guard_grace_s`: a busy host starts the check slowly), ``matcher`` the hook's own tool matcher ("" = it is
    asked about every tool), ``seen_as`` further names the client's stream gives those tools."""

    mark: Path
    laid: int | None  #: the date the launch gave it (`lay_mark`); None: its record is lost
    grace_s: float
    matcher: str = ""
    seen_as: tuple[str, ...] = ()
    asked_at: float | None = None  #: when the first call the guard had to see went by
    settled: str = ""  #: LOADED, NOT_LOADED or UNPROVEN once it is known

    def _concerns(self, name: str) -> bool:
        return not self.matcher or name in self.seen_as or bool(re.search(self.matcher, name))

    def event(self, ev: Any, now: float) -> None:
        """Note the first tool call of the stream that the guard had to be asked about."""
        if self.asked_at is None and ev.event == "tool":
            if self._concerns(str((ev.fields or {}).get("name") or "")):
                self.asked_at = now

    def verdict(self, now: float) -> str:
        """LOADED, NOT_LOADED, UNPROVEN, or "" while it cannot be told; told once."""
        if self.settled or self.asked_at is None:
            return ""
        if marked(self.mark, self.laid):
            self.settled = LOADED
        elif now - self.asked_at >= self.grace_s:
            self.settled = (
                NOT_LOADED if self.laid is not None and _markable(self.mark) else UNPROVEN
            )
        return self.settled
