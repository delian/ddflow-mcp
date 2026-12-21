"""`ddflow resources`: one normalised picture of host capacity (RES-probe-port).

Read-only. The same payload feeds the CLI (`--json`) and the MCP tool: every figure is a
percentage or null (unknown, never 0), with the reason each unknown one is unknown.
"""

from __future__ import annotations

from pathlib import Path

from ...config import Config
from ...core import outcome as O
from ...core import resources as R
from ...core.resources import pressure
from ...infra import hostprobe
from ...services import resourcepressure as RP

#: The probe `resources` reads; tests replace it with a `FakeHostResources`.
_PROBE_FACTORY = hostprobe.default_probe


def resources(repo: Path, *, agent: str = "") -> O.Outcome:
    """Read the host's capacity now."""
    repo = Path(repo)
    probe = _PROBE_FACTORY(repo, repo / ".ddflow" / "worktrees")
    r = probe.read()
    cfg = Config.load(repo)
    judged = pressure(r, RP.marks_from(cfg.schedule.signals, RP.section_of(cfg)))
    extra = {"level": judged.level, "signal": judged.signal, "hint": judged.hint}
    if all(getattr(r, f) is None for f in R.FIELDS):
        # nothing could be measured: "could not tell" is exit 2, never a quiet success
        return O.nothing(
            "resources", "no host figure could be read", text=R.line(r), **r.to_dict(), **extra
        )
    return O.ok("resources", text=R.line(r), **r.to_dict(), **extra)
