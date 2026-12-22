"""The one-line host figure every status surface carries (RES-surface-compact).

Ports and adapters: the reading comes through the ``HostResources`` port (the Linux adapter
``infra.hostprobe`` by default, ``FakeHostResources`` in tests); the clock is the ``Clock`` port's monotonic (a parameter).

One reading per command: the line is cached for a second per repository, so a command that
shows it in two places samples once. Sampling is the cheap probe (no subprocess) bounded to
one second a reader. When ``[resources].surface_line`` is false the line is empty and the surface is exactly what it
was; when nothing can be read it says ``host: unknown``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..adapters import clock as ADPC
from ..adapters.host_resources import FIELDS, HostResources
from ..core.resources import compact, pressure
from ..infra import hostprobe
from . import resourcepressure as RP

#: Seconds a reading is reused: long enough for one command, too short to go stale.
_CACHE_S = 1.0
#: Seconds one reader may take on a loaded host (the probe's own bound).
_READ_BUDGET_S = 1.0
#: Most repositories remembered at once (a long-lived server sees many paths).
_CACHE_MAX = 16
_cache: dict[tuple[str, str], tuple[float, str]] = {}
_lock = threading.Lock()  # a server answers on several threads: lookup and store are atomic


def host_line(
    repo: Path,
    cfg: Any,
    probe: HostResources | None = None,
    clock: Callable[[], float] = ADPC.DEFAULT.monotonic,
) -> str:
    """``host: ok cpu 41% ...`` for this repository, or ``""`` when the surface line is off."""
    if not cfg.resources.surface_line:
        return ""
    injected = probe is not None
    marks = RP.marks_from(cfg.schedule.signals, RP.section_of(cfg))
    key = (str(repo), repr(marks))  # another config's marks judge the same reading differently
    with _lock:  # lookup, read and store are one critical section: one sample per window
        hit = _cache.get(key)
        if not injected and hit is not None and clock() - hit[0] < _CACHE_S:
            _cache[key] = _cache.pop(key)  # a use keeps the reading from being evicted first
            return hit[1]
        if probe is None:
            built = hostprobe.default_probe(repo, repo / ".ddflow" / "worktrees")
            built.timeout_s = _READ_BUDGET_S
            probe = built
        reading = probe.read()
        line = compact(reading, pressure(reading, marks))
        if not injected:
            _cache.pop(key, None)
            while len(_cache) >= _CACHE_MAX:
                del _cache[next(iter(_cache))]  # the least recently used goes
            _cache[key] = (clock(), line)  # stamped after the read, so a slow read counts once
    return line


def gate_evidence(gate_id: str, cwd: Path, cfg: Any) -> dict[str, str]:
    """``{"host": line}`` for the compute gates (ci, unit_tests), else nothing."""
    line = host_line(cwd, cfg) if cfg is not None and gate_id in ("ci", "unit_tests") else ""
    return {"host": line} if line else {}


def brief_block(repo: Path, cfg: Any) -> str:
    """The line plus a blank line for the brief, or ``""`` when the line is off."""
    line = host_line(repo, cfg)
    return line + "\n\n" if line else ""


def text_suffix(repo: Path, cfg: Any) -> str:
    """``"\n<line>"`` to append to a text view, or ``""`` when there is no line."""
    line = host_line(repo, cfg)
    return f"\n{line}" if line else ""


def doctor_notes(repo: Path, cfg: Any, probe: HostResources | None = None) -> list[str]:
    """What `ddflow doctor` says about the host (never a problem, only notes): the line when the
    level is not ok, and which figures this platform cannot supply and why."""
    if not cfg.resources.surface_line:
        return []
    if probe is None:
        probe = hostprobe.default_probe(repo, repo / ".ddflow" / "worktrees")
        probe.timeout_s = _READ_BUDGET_S  # type: ignore[attr-defined]
    reading = probe.read()
    judged = pressure(reading, RP.marks_from(cfg.schedule.signals, RP.section_of(cfg)))
    notes = [compact(reading, judged)] if judged.level != "ok" else []
    missing = [f for f in FIELDS if getattr(reading, f) is None]
    if missing:
        why = "; ".join(f"{n} ({reading.reasons.get(n, 'unknown')})" for n in missing)
        notes.append(
            f"host figures unavailable here: {why} -- the pressure level steers by the "
            "figures that remain, and an unknown figure never raises it"
        )
    return notes
