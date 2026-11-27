"""What delegating to and from each agent looks like, from the harness descriptors and the spawn facts
(P-spawn.prompt): the rows of the README's delegate table (`surfaces.delegate_table`).

Per agent: how ddflow starts it as a WORKER (a supervised lane through `spawn --run`, a headless argv
the master runs, or a printed brief), its own subagent call when it is the MASTER (and whether that
call blocks the master for the child's whole run), and what to avoid. Shipped descriptors only, so
the table is the same for every project.
"""

from __future__ import annotations

from ..services.lanes import prepare as PR
from ..services.spawn import facts as F
from .harness import agent_table

LANE = "supervised lane (`spawn --run`)"
PROCESS = "headless argv (plan route `process`)"
MANUAL = "printed brief (plan route `manual`)"


def worker_route(harness: str) -> str:
    """How ddflow starts ``harness`` as a worker, at best."""
    if PR.why_not(harness) == "":
        return LANE
    facts = F.load(harness)
    return PROCESS if facts is not None and facts.argv else MANUAL


def native_call(harness: str) -> tuple[str, str]:
    """(the harness's own subagent tool or "", whether that call blocks the master: "yes", "no"
    or "unknown", as its descriptor records it; a fact nobody read stays unknown)."""
    facts = F.load(harness)
    if facts is None or facts.native is None:
        return "", "unknown"
    blocking = facts.spawn.get("native.blocking") if facts.spawn is not None else None
    return facts.native.tool, blocking if blocking in ("yes", "no") else "unknown"


def avoid(route: str, tool: str, blocks: str) -> str:
    """The one thing to avoid when delegating with this agent, "" when nothing stands out."""
    if tool and blocks == "yes":
        return f"long work in its own blocking `{tool}` call: as master, delegate it through `ddflow spawn`"
    if tool and blocks == "unknown":
        return f"long work in its own `{tool}` call (blocking not on record): as master, prefer `ddflow spawn`"
    if route == PROCESS:
        return "an unsupervised run has no budget stop: record its result with the plan's `record` call"
    if route == MANUAL:
        return "expecting ddflow to start it: hand the brief to a person"
    return ""


_BLOCKS = {"yes": " (blocks the master)", "no": "", "unknown": " (blocking not on record)"}


def rows() -> list[tuple[str, str, str, str, str]]:
    """(title, id, as a worker, its own subagent call, avoid) per descriptor, in rank order."""
    out = []
    for title, hid, *_rest in agent_table():
        route = worker_route(hid)
        tool, blocks = native_call(hid)
        call = f"`{tool}`{_BLOCKS[blocks]}" if tool else "none on record"
        out.append((title, hid, route, call, avoid(route, tool, blocks)))
    return out
