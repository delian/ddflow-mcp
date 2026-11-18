"""Which live gate run a `kill` command line would reach (Bdc36133113).

A shell under another agent SIGTERMed detached gate runs, each loss 1-4 hours of suite queue.
The running registry (`.ddflow/runs/<item>/<gate>.running.<pid>.json`) names the live runs;
the command hook (`forbidden`) asks here and refuses the kill. Only literal numeric pids (and a
`-PGID` group, whose leader a gate run is) are resolved, not `$VAR` or `$(cat f)`, which a hook
cannot expand; a pattern kill is already a forbidden entry.
"""

from __future__ import annotations

from pathlib import Path

from ..adapters import git
from .gates import running as R

_TOP_AND_COMMON = 2


def _roots(cwd: str | Path) -> list[Path]:
    """The trees whose registry to consult: this checkout, the primary, and each lane worktree
    under the primary (a lane's gate run marks its own tree)."""
    here = Path(cwd or Path.cwd())
    top = git.run(here, "rev-parse", "--show-toplevel", "--git-common-dir")
    lines = top.out.split("\n")
    if not top.ok or len(lines) < _TOP_AND_COMMON:
        return [here]
    primary = (here / lines[1]).resolve().parent
    wts = primary / ".ddflow" / "worktrees"
    return [Path(lines[0]), primary, *(sorted(wts.iterdir()) if wts.is_dir() else [])]


def live_target(args: list[str], cwd: str | Path) -> tuple[int, R.Marker] | None:
    """The first (pid, marker) of a live gate run among the `kill` arguments `args`, else None.
    Signal 0 only probes liveness (the wait-loop idiom), so it names nothing."""
    if "-0" in args or "-s0" in args:
        return None
    pids = [int(w.lstrip("-")) for w in args if w.lstrip("-").isdigit()]
    if not pids:
        return None
    roots = _roots(cwd)
    for pid in pids:
        for root in roots:
            m = R.gate_run_for_pid(root, pid)
            if m is not None:
                return pid, m
    return None
