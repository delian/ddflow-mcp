"""Does an upgrade reach the MCP servers that run now without a restart (SU-upgrade-report)?

One judgement per running `ddflow-mcp` shim of the project, from the record each keeps under
`.ddflow/local/mcp-servers/` (`mcpshim.stale`) and the source on disk now:

* `current`: it runs the code on disk;
* `soft`: only its worker's source changed. The shim swaps the worker by itself, before one of the
  coming calls (it looks at most every `[mcp].shim_stale_check_every_s`, and puts a swap off while
  too many old workers still serve calls): no restart;
* `hard`: its agent must be restarted (or the MCP server reconnected), with the reason. The shim's
  own code changed, which a worker swap does not replace, and it may not restart itself
  ([mcp].shim_hard_restart), was not asked to, or could not; or the swap is off; or the shim is
  from a ddflow that did not record what it runs, so nothing says that it is soft;
* `unknown`: its record, or all of them, could not be read. Never shown as "none".

What it cannot see: a shim that has not started a worker yet (it has no record), a server started
without the shim, and what a changed tool list means to the client (SU-upgrade-integration).
It starts and signals nothing. `ask` leaves the running shims a note, which one that may restart
itself reads (SU-upgrade-integration); everything else only reads.

Ports and adapters: no new one. The records, the source scan and the pid check are
`mcpshim.stale`'s, the one module that may do them by hand; this one (api layer, the only layer
above it that may import it) judges and words what they say.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from functools import cache, partial
from pathlib import Path
from typing import Any

from ...mcpshim import stale as ST
from ...mcpshim.limits import RESTART_AUTO, RESTART_OFF, RESTART_ON_UPGRADE

CURRENT, SOFT, HARD, UNKNOWN = "current", "soft", "hard", "unknown"
#: Pids named per line, and lines of reasons; the rest is a count.
SHOWN = 8
#: Characters of a reason a record gives: it is a file's text, not ours.
REASON_CHARS = 160

_FIRST = (UNKNOWN, HARD, SOFT, CURRENT)
_TODO = {
    CURRENT: "nothing to do",
    SOFT: "no restart needed",
    HARD: "restart the agent, or reconnect its MCP server",
    UNKNOWN: "`ddflow doctor` may say more",
}


def _own(rec: dict[str, Any], asked: bool) -> tuple[str, str]:
    """The shim's own code changed: does it take the new one by itself?"""
    why = "the shim's own code changed, which a worker swap does not replace"
    if said := " ".join(str(rec.get("refused") or "").split())[:REASON_CHARS]:
        return HARD, f"{why}; it could not restart itself: {said}"
    may = rec.get("restart", RESTART_OFF)
    if may == RESTART_AUTO or (may == RESTART_ON_UPGRADE and asked):
        return SOFT, "it restarts itself on the same connection, at one of its coming calls"
    if may == RESTART_ON_UPGRADE:
        return HARD, f"{why}; `ddflow upgrade --apply` asks it to restart itself"
    return HARD, why


def _judge(
    rec: dict[str, Any],
    stamps: Callable[[str], tuple[str, str]],
    asked: Callable[[str], bool],
) -> tuple[str, str]:
    worker, own = stamps(rec["src_root"])
    if "shim" not in rec:
        return HARD, "it was started by an older ddflow that did not record what it runs"
    if rec["shim"] != own:
        return _own(rec, asked(own))
    if rec["stamp"] == worker:
        return CURRENT, "it runs the code on disk"
    if rec.get("swap"):
        return SOFT, "it takes the new code by itself, at one of its coming calls"
    return HARD, "its worker swap is off ([mcp].on_upgrade = off)"


def servers(repo: Path) -> list[dict[str, Any]]:
    """`{pid, class, why}` of each running shim of the project. Never raises."""

    @cache  # many servers run from one source: it is read once
    def stamps(root: str) -> tuple[str, str]:
        return ST.stamp(ST.scan(root)), ST.stamp(ST.own_scan(root))

    try:
        found, unread, cut = ST.survey(repo)
    except OSError as exc:
        why = f"the records of the running MCP servers could not be read ({type(exc).__name__})"
        return [{"pid": 0, "class": UNKNOWN, "why": why}]
    out = []
    for rec in found:
        try:
            kind, why = _judge(rec, stamps, partial(ST.asked, repo))
        except (OSError, ValueError) as exc:  # this one's source; the others are still judged
            kind, why = UNKNOWN, f"its source could not be read ({type(exc).__name__})"
        out.append({"pid": rec["pid"], "class": kind, "why": why})
    out += [{"pid": p, "class": UNKNOWN, "why": "its record could not be read"} for p in unread]
    if cut:
        why = f"{cut} more running server(s) were not looked at (at most {ST.MAX_RECORDS} are)"
        out.append({"pid": 0, "class": UNKNOWN, "why": why})
    return out


def ask(repo: Path) -> None:
    """After an upgrade: ask the running shims to restart on the shim code that is on disk now.
    Only one with [mcp].shim_hard_restart = on_upgrade that runs older code heeds it, at one of
    its coming calls. A courtesy: when it cannot be written, `servers` still calls them hard."""
    stamps = set()
    try:
        for root in {rec["src_root"] for rec in ST.survey(repo)[0]}:
            with suppress(OSError, ValueError):  # a damaged record: `servers` says so
                stamps.add(ST.stamp(ST.own_scan(root)))
        if stamps:
            ST.ask(repo, stamps)
    except OSError:
        pass


def _headline(rows: list[dict[str, Any]]) -> str:
    """How many servers run, by class. A row without a pid stands for an unknown number."""
    known = [r for r in rows if r["pid"]]
    if not known:
        return "running MCP servers of this project: how many is unknown"
    count = {k: sum(r["class"] == k for r in known) for k in _TODO}
    total = ", ".join(f"{n} {k}" for k, n in count.items() if n)
    least = "at least " if len(known) < len(rows) else ""
    return f"running MCP servers of this project: {least}{len(known)} ({total})"


def _line(kind: str, why: str, pids: list[int]) -> str:
    named = ", ".join(str(p) for p in pids[:SHOWN] if p)
    more = f", +{len(pids) - SHOWN} more" if len(pids) > SHOWN else ""
    return f"  [{kind}] {why}: {_TODO[kind]}" + (f" (pid {named}{more})" if named else "")


def render(rows: list[dict[str, Any]]) -> list[str]:
    """The servers as text lines, one per class and reason, what needs a person first; none when
    there is no server."""
    if not rows:
        return []
    groups: dict[tuple[str, str], list[int]] = {}
    for r in sorted(rows, key=lambda r: _FIRST.index(r["class"])):
        groups.setdefault((r["class"], r["why"]), []).append(r["pid"])
    lines = [_headline(rows)]
    lines += [_line(kind, why, pids) for (kind, why), pids in list(groups.items())[:SHOWN]]
    if len(groups) > SHOWN:
        lines.append(f"  +{len(groups) - SHOWN} more reason(s): `ddflow --json upgrade --status`")
    return lines
