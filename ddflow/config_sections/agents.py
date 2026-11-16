"""The `[agents]` section: which coding agents a project uses, as ddflow sees them.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("agents")
@dataclass
class AgentsConfig:
    """Detecting which agent connects (P-agent-lifecycle.detect)."""

    detect: bool = knob(
        True,
        doc="Whether an MCP connection is told apart as an agent. When on (the default) the connecting client's `clientInfo`, the environment markers, the process ancestry and a hook's `--harness` argument are resolved against the descriptors' `[detect]` tables into (descriptor id, version, confidence), and the result is recorded once per distinct connection in the git-ignored `.ddflow/local/agents_seen.jsonl`. The record is an OBSERVATION: it never proves the agent is onboarded and nothing is written for it. A client no descriptor names resolves to `generic` with the MCP-only ladder. Off: nothing is resolved or recorded.",
    )
    detect_max_rows: int = knob(
        200,
        doc="The most rows `.ddflow/local/agents_seen.jsonl` keeps; the oldest are dropped when a new observation would pass it. 0 records nothing.",
        check=int_at_least(0),
    )
    detect_process_depth: int = knob(
        6,
        doc="How many ancestors of the server process are read (their command names, from /proc) to recognise a harness by a descriptor's `[detect] process_names`. 0 reads none, so only `clientInfo`, the environment and the hook argument decide.",
        check=int_at_least(0),
    )
