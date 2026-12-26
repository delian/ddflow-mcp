"""Did the lane's guard really load (B478b52204e)? The launch writes a hook or plugin into the lane's home;
only the client decides whether it runs it. opencode 2.x did not for weeks, and the lanes were still
reported as guarded.

The proof costs no change to the consented plugin text: the command every lane hook runs
(`lanehooks.check_argv`) first leaves a MARK in the lane's home. The supervisor sees the lane's tool
calls in its stream; a call the guard had to be asked about, with no mark a grace time later, means
that the guard did not run. The operator decided what follows (Q152da67124): a lane with full access
is stopped, any other goes on and is shown as not guarded.

Ports and adapters: one file's existence, read with pathlib, and a trial write through
`infra.fsio`; the time and what follows are the caller's."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...infra.fsio import atomic_write

#: The mark's file name, beside the lane hook manifest.
MARK = "guard-ran"
LOADED, NOT_LOADED = "loaded", "not loaded"
#: No mark, but none could be left either: the lane's home takes no file (a full disk, read-only).
UNPROVEN = "not proven"
#: The end signal and class of a full-access lane that is stopped for it (`lanes.ended`).
SIGNAL = "unguarded"
WHY = (
    "its guard did not run: a tool call went by without ddflow's lane hook being asked, so forbidden "
    "writes and commands were not refused before they ran"
)
_WHY = {
    NOT_LOADED: WHY,
    UNPROVEN: "it cannot be told whether its guard runs: the lane's home takes no file, so the guard "
    "cannot leave its mark there",
}


def why(guard: str) -> str:
    """Why a lane is not taken for guarded ("" when it is, or while that is not known)."""
    return _WHY.get(guard, "")


def mark_path(home: Path, dir_name: str) -> Path:
    return Path(home) / dir_name / MARK


def leave_mark(mark: Path) -> str:
    """One line of Python for the start of the check command: leave the mark, never fail."""
    code = f"try:\n open({str(mark)!r}, 'a').close()\nexcept OSError:\n pass"
    return f"exec({code!r}); "


def lines(guard: str) -> list[str]:
    """What `spawn status LANE` says of a lane's ``guard``: nothing while it is not known."""
    return [f"  guard {guard}" + (f": {why(guard)}" if why(guard) else "")] if guard else []


def flag(guard: str) -> str:
    """The end of the lane's row in the list."""
    return {NOT_LOADED: "  NOT GUARDED", UNPROVEN: "  GUARD NOT PROVEN"}.get(guard, "")


def _takes_files(folder: Path) -> bool:
    """Whether a mark could have been left: tried, since a full disk shows only when written to."""
    probe = folder / f"{MARK}-probe"
    try:
        atomic_write(probe, "probe")
        probe.unlink()
    except OSError:
        return False
    return True


@dataclass
class Watch:
    """One run's question: was the guard asked? ``grace_s`` is how long the mark may take after such a
    call (`[lanes].guard_grace_s`: a busy host starts the check slowly), ``matcher`` the hook's own tool matcher ("" = it is
    asked about every tool), ``seen_as`` further names the client's stream gives those tools."""

    mark: Path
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
        if self.mark.exists():
            self.settled = LOADED
        elif now - self.asked_at >= self.grace_s:
            self.settled = NOT_LOADED if _takes_files(self.mark.parent) else UNPROVEN
        return self.settled
