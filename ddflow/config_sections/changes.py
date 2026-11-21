"""The `[changes]` section: the change feed that tells a running session a record changed
(B-rc-changes, contract rows RC6/RC3/RC8/RC9 of D-record-surface-contract).

Re-exported from `ddflow.config`, which assembles `Config` from every section. Read by
`ddflow.services.hookdoors` (every door) and `ddflow.api.changes` (`ddflow changes`). Every
number is a knob: set it for the project, this machine, a run (DDFLOW_CHANGES_*) or over MCP
with `ddflow_configure`; an organisation may lock it."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob


def _count(value: object) -> str:
    ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return "" if ok else "a whole number of zero or more"


@declare("changes")
@dataclass
class ChangesConfig:
    """The change feed: BINDING changes (a rule or decision an agent must follow, a record
    awaiting the operator's acknowledgement) reach a running session through the doors its
    harness already calls; the rest are counted, never pushed."""

    enabled: bool = knob(
        True,
        doc="Whether the change feed is on (default true). false: the brief carries no `Changed since you last looked` section, claim and the hooks add nothing and an MCP reply carries no `note:`; `ddflow changes` still answers on request. No daemon is involved either way: the feed rides the calls a session already makes.",
    )
    min_interval_s: int = knob(
        60,
        check=_count,
        doc="The fewest seconds between two pushes of the feed through a prompt, pre-tool or post-tool hook, or an MCP reply, to one reader (default 60; 0 pushes at every call). A binding change not yet delivered waits for the next door after the interval, so a burst of tool calls does not repeat it.",
    )
    brief_max_lines: int = knob(
        5,
        check=_count,
        doc="The most changes the brief's `Changed since you last looked` section lists (default 5; binding first, then `+M more: ddflow changes`). 0 lists none and keeps only the count line.",
    )
    hook_max_tokens: int = knob(
        200,
        check=_count,
        doc="The most tokens (estimated as a quarter of the characters) one hook or MCP push may carry (default 200). The lines are cut from the bottom; the count line stays.",
    )
    inject_binding_only: bool = knob(
        True,
        doc="Whether a hook or an MCP reply carries BINDING changes only (default true). false also pushes informational changes (a lesson or research note recorded); the brief and `ddflow changes` always list both.",
    )
