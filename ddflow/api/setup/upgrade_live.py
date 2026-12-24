"""Does an upgrade reach the MCP servers that run now without a restart (SU-upgrade-report)?

One judgement per running `ddflow-mcp` shim of the project, from the record each keeps under
`.ddflow/local/mcp-servers/` (`mcpshim.stale`) and the source on disk now:

* `current`: it runs the code on disk;
* `soft`: only its worker's source changed. The shim swaps the worker before the next call: no
  restart;
* `hard`: its agent must be restarted (or the MCP server reconnected), with the reason. The shim's
  own code changed, which a worker swap does not replace; or the swap is off; or the shim is
  from a ddflow that did not record what it runs, so nothing says that it is soft;
* `unknown`: the records could not be read. Never shown as "none".

What it cannot see: a shim that has not started a worker yet (it has no record), a server started
without the shim, and what a changed tool list means to the client (SU-upgrade-integration).
Reads only: it swaps, starts and signals nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any

from ...mcpshim import stale as ST

CURRENT, SOFT, HARD, UNKNOWN = "current", "soft", "hard", "unknown"
#: Pids named per line; the rest is a count.
SHOWN = 8

_TODO = {
    CURRENT: "nothing to do",
    SOFT: "no restart needed",
    HARD: "restart the agent, or reconnect its MCP server",
    UNKNOWN: "`ddflow doctor` may say more",
}


def _judge(rec: dict[str, Any], stamps: Callable[[str], tuple[str, str]]) -> tuple[str, str]:
    worker, own = stamps(rec["src_root"])
    if "shim" not in rec:
        return HARD, "it was started by an older ddflow that did not record what it runs"
    if rec["shim"] != own:
        why = "the shim's own code changed, which a worker swap does not replace"
        return HARD, f"{why}; it could not restart itself: {rec['refused']}" if rec.get(
            "refused"
        ) else why
    if rec["stamp"] == worker:
        return CURRENT, "it runs the code on disk"
    if rec.get("swap"):
        return SOFT, "it takes the new code on its next call"
    return HARD, "its worker swap is off ([mcp].on_upgrade = off)"


def servers(repo: Path) -> list[dict[str, Any]]:
    """`{pid, class, why}` of each running shim of the project. Never raises."""

    @cache  # many servers run from one source: it is read once
    def stamps(root: str) -> tuple[str, str]:
        return ST.stamp(ST.scan(root)), ST.stamp(ST.own_scan(root))

    try:
        out = []
        for rec in ST.records(repo):
            kind, why = _judge(rec, stamps)
            out.append({"pid": rec["pid"], "class": kind, "why": why})
        return out
    except (OSError, ValueError, KeyError, TypeError) as exc:
        why = f"the records of the running MCP servers could not be read ({type(exc).__name__})"
        return [{"pid": 0, "class": UNKNOWN, "why": why}]


def render(rows: list[dict[str, Any]]) -> list[str]:
    """The servers as text lines, one per class and reason; none when there is no server."""
    if not rows:
        return []
    groups: dict[tuple[str, str], list[int]] = {}
    for kind in (HARD, UNKNOWN, SOFT, CURRENT):  # what needs a person first
        for r in rows:
            if r["class"] == kind:
                groups.setdefault((kind, r["why"]), []).append(r["pid"])
    count = {k: sum(r["class"] == k for r in rows) for k in (HARD, UNKNOWN, SOFT, CURRENT)}
    total = ", ".join(f"{n} {k}" for k, n in count.items() if n)
    lines = [f"running MCP servers of this project: {len(rows)} ({total})"]
    for (kind, why), pids in groups.items():
        named = ", ".join(str(p) for p in pids[:SHOWN] if p)
        more = f", +{len(pids) - SHOWN} more" if len(pids) > SHOWN else ""
        who = f" (pid {named}{more})" if named else ""
        lines.append(f"  [{kind}] {why}: {_TODO[kind]}{who}")
    return lines
