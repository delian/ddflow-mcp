"""The one-line host figure every status surface carries (RES-surface-compact).

One reading per command: the line is cached for a second per repository, so a command that
shows it in two places samples once. Sampling is the cheap probe (no subprocess) bounded to
one second a reader. When ``[resources].surface_line`` is false, or nothing can be read, the
line is empty and the surface is exactly what it was.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ..adapters.host_resources import FIELDS, HostResources
from ..core.resources import compact, pressure
from ..infra import hostprobe
from . import resourcepressure as RP

#: Seconds a reading is reused: long enough for one command, too short to go stale.
_CACHE_S = 1.0
#: Seconds one reader may take on a loaded host (the probe's own bound).
_READ_BUDGET_S = 1.0
_cache: dict[str, tuple[float, str]] = {}


def host_line(repo: Path, cfg: Any, probe: HostResources | None = None) -> str:
    """``host: ok cpu 41% ...`` for this repository, or ``""`` when the surface line is off."""
    if not cfg.resources.surface_line:
        return ""
    injected = probe is not None
    key = str(repo)
    now = time.monotonic()
    hit = _cache.get(key)
    if not injected and hit is not None and now - hit[0] < _CACHE_S:
        return hit[1]
    if probe is None:
        built = hostprobe.default_probe(repo, repo / ".ddflow" / "worktrees")
        built.timeout_s = _READ_BUDGET_S
        probe = built
    reading = probe.read()
    marks = RP.marks_from(cfg.schedule.signals, RP.section_of(cfg))
    line = compact(reading, pressure(reading, marks))
    if not injected:
        _cache[key] = (now, line)
    return line


def brief_block(repo: Path, cfg: Any) -> str:
    """The line plus a blank line for the brief, and only when the host is not ok: a quiet host
    adds nothing to the start cost and the brief stays deterministic."""
    line = host_line(repo, cfg)
    return "" if not line or line.startswith("host: ok") else line + "\n\n"


def text_suffix(repo: Path, cfg: Any) -> str:
    """``"\n<line>"`` to append to a text view, or ``""`` when there is no line."""
    line = host_line(repo, cfg)
    return f"\n{line}" if line else ""


def doctor_notes(repo: Path, cfg: Any, probe: HostResources | None = None) -> list[str]:
    """What `ddflow doctor` says about the host (never a problem, only notes): the line when the
    level is not ok, and which figures this platform cannot supply and why."""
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
