"""`python -m ddflow.surfaces.delegate_table [README.md]`: rewrite the README's table of what delegating to
and from each agent looks like, from the harness descriptors and the spawn facts (P-spawn.prompt).

Per agent: how ddflow starts it as a WORKER (a supervised lane through `spawn --run`, a headless argv
the master runs, or a printed brief), its own subagent call when it is the MASTER (and whether that
call blocks the master for the child's whole run), and what to avoid. Rendered from the shipped
descriptors only, so the table is the same for every project; `ddflow spawn --plan` gives the answer
for this project's overrides at the moment of use.
"""

from __future__ import annotations

import re
import sys

from ..api.harness import agent_table
from ..services.lanes import prepare as PR
from ..services.spawn import facts as F
from ..views.readme_region import Region

REGION = "README/delegate"
LANE = "supervised lane (`spawn --run`)"
PROCESS = "headless argv (plan route `process`)"
MANUAL = "printed brief (plan route `manual`)"


def worker_route(harness: str) -> str:
    """How ddflow starts ``harness`` as a worker, at best."""
    if PR.why_not(harness) == "":
        return LANE
    facts = F.load(harness)
    return PROCESS if facts is not None and facts.argv else MANUAL


def native_call(harness: str) -> tuple[str, bool]:
    """(the harness's own subagent tool or "", whether its descriptor says that call blocks)."""
    facts = F.load(harness)
    if facts is None or facts.native is None:
        return "", False
    blocking = facts.spawn.get("native.blocking") if facts.spawn is not None else None
    return facts.native.tool, blocking == "yes"


def avoid(route: str, tool: str, blocks: bool) -> str:
    """The one thing to avoid when delegating with this agent, "" when nothing stands out."""
    if blocks:
        return (
            f"long work in its blocking `{tool}` call: delegate it with `spawn --run` or `process`"
        )
    if route == PROCESS:
        return "an unsupervised run has no budget stop: record its result with the plan's `record` call"
    if route == MANUAL:
        return "expecting ddflow to start it: hand the brief to a person"
    return ""


def rows() -> list[tuple[str, str, str, str, str]]:
    """(title, id, as a worker, its own subagent call, avoid) per descriptor, in rank order."""
    out = []
    for title, hid, *_rest in agent_table():
        route = worker_route(hid)
        tool, blocks = native_call(hid)
        call = (
            f"`{tool}`" + (" (blocks the master)" if blocks else "") if tool else "none on record"
        )
        out.append((title, hid, route, call, avoid(route, tool, blocks)))
    return out


def render(_readme: str = "") -> str:
    """The region, markers included: one row per descriptor."""
    lines = [
        "| Agent | Id | Started as a worker by | Its own subagent call (as master) | Avoid |",
        "|---|---|---|---|---|",
    ]
    lines += [f"| {t} | `{h}` | {w} | {c} | {a or '-'} |" for t, h, w, c, a in rows()]
    lines += [
        "",
        "Any agent is the master the same way: the `delegate` prompt (MCP prompt, `ddflow prompts get "
        "delegate`, and the `ddflow-delegate` skill `adopt` writes into each agent's skills directory) "
        "starts with `ddflow spawn --plan --master auto`, which picks the route for this pair.",
    ]
    return _REGION.block(re.sub(r"[ \t]+\n", "\n", "\n".join(lines)))


_REGION = Region(REGION, "delegate table", render)
replace = _REGION.replace
hand_edited = _REGION.hand_edited


def main(argv: list[str]) -> int:
    return _REGION.main(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
