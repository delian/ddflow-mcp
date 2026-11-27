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

from ..api.delegate import LANE, MANUAL, PROCESS, avoid, native_call, rows, worker_route
from ..views.readme_region import Region

REGION = "README/delegate"
__all__ = [
    "LANE",
    "MANUAL",
    "PROCESS",
    "REGION",
    "avoid",
    "native_call",
    "render",
    "rows",
    "worker_route",
]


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
