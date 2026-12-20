"""`ddflow resources`: one normalised picture of host capacity (RES-probe-port).

Read-only. The same payload feeds the CLI (`--json`) and the MCP tool: every figure is a
percentage or null (unknown, never 0), with the reason each unknown one is unknown.
"""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...core import resources as R
from ...infra import hostprobe

#: The probe `resources` reads; tests replace it with a `FakeHostResources`.
_PROBE_FACTORY = hostprobe.default_probe


def resources(repo: Path, *, agent: str = "") -> O.Outcome:
    """Read the host's capacity now."""
    repo = Path(repo)
    probe = _PROBE_FACTORY(repo, repo / ".ddflow" / "worktrees")
    r = probe.read()
    if all(getattr(r, f) is None for f in R.FIELDS):
        # nothing could be measured: "could not tell" is exit 2, never a quiet success
        return O.nothing("resources", "no host figure could be read", text=R.line(r), **r.to_dict())
    return O.ok("resources", text=R.line(r), **r.to_dict())
