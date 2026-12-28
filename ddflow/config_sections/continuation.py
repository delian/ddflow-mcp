"""The `[continuation]` section: whether ddflow keeps an agent going when it stops (P-agent-parity.continuation).

Named `continuation`, not `continue`: `continue` is a Python keyword and cannot be a `Config` field.
Decision D-continue-default-plain-auto-2026-11-27: the default is `auto`, which also picks the next
ready item; the limits below stop it, and `ask` / `off` are one setting away per project, per
harness (`harness_modes`) and per session (the operator's `session_off_phrase`).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ..core.continuation import LOOP_GUARDS, MODES
from ._docs import declare, int_at_least, knob


def _harness_modes(v: object) -> str:
    ok = isinstance(v, dict) and all(
        isinstance(k, str) and isinstance(m, str) and m in MODES for k, m in v.items()
    )
    return "" if ok else f"a table of harness id = one of {list(MODES)}"


def _phrase(v: object) -> str:
    return "" if isinstance(v, str) and v.strip() else "a non-empty phrase"


def _fraction(v: object) -> str:
    ok = isinstance(v, int | float) and not isinstance(v, bool) and 0 < v <= 1
    return "" if ok else "a fraction above 0 and at most 1"


@declare("continuation")
@dataclass
class ContinuationConfig:
    """When an agent stops, ddflow decides whether it continues (the Stop-hook block, etc.)."""

    mode: str = knob(
        "auto",
        doc="When an agent stops (its harness's stop event: a Stop hook, a plugin's idle event, ...), ddflow decides whether it continues: `auto` (default, decision D-continue-default-plain-auto-2026-11-27) makes the agent continue with the item it holds, or else with the next ready item, whenever the queue has work, interactive sessions included; `ask` only suggests the next step without forcing it; `off` never continues. The limits always stop it: a quota pause, an ask of the agent's waiting for the operator, `max_consecutive`, and the harness's loop guard (`loop_guard`). Per harness: `harness_modes`; per session: the operator says `session_off_phrase`.",
        choices=MODES,
        strictest=("off", "never pushes an agent past its own stop"),
    )
    harness_modes: dict[str, str] = knob(
        factory=dict,
        doc='A mode per harness id, over `mode` (e.g. `{ <harness id> = "ask" }`); a harness left out uses `mode`.',
        check=_harness_modes,
    )
    user_mode: str = knob(
        "inherit",
        doc="The mode for a USER-RUN session: one ddflow did not launch as a lane (no `lane.launched` note for its agent), such as a person's own agent beside ddflow-managed lanes of the same harness. `inherit` (default, decision D-continue-default-plain-auto-2026-11-27) uses `harness_modes` / `mode` as before; `off` never re-prompts a user session, `ask` only suggests, `auto` continues it. The session's own off/on phrase still wins; a ddflow lane never reads this (its stop latch is its own). `docs/ddflow/coresident-agents.md`.",
        choices=("inherit", *MODES),
        strictest=("off", "a user-run session is never pushed past its own stop"),
    )
    max_consecutive: int = knob(
        10,
        doc="Most continuations ddflow forces in a row before it lets the agent stop; the count resets when the operator speaks (a prompt). 0 means no cap of ddflow's own (the harness's loop guard still applies).",
        check=int_at_least(0),
    )
    max_reoffers: int = knob(
        2,
        doc="How many times ddflow offers the same ready item to a session that has not claimed it before it parks that offer for the session and offers the next ready item, or lets the agent stop when none is left (a coordinator that delegates, or a session that cannot take the item, would otherwise be re-offered it after every answer). The park survives the operator speaking and a spell of the item not being ready; its count is forgotten when the item is removed or finished, when this agent holds it, or when the operator says `session_on_phrase`. Only offers ddflow forces count (`ask` mode only suggests). 0 never parks.",
        check=int_at_least(0),
    )
    max_waits: int = knob(
        10,
        doc="Most stops a session spends waiting on background subagents its harness reports running (the descriptor's `[continuation] background_field`) before ddflow goes on and offers the ready work again; the count resets when the operator speaks and when none is reported. Bounds the wait so a hung subagent never silences the queue.",
        check=int_at_least(1),
    )
    unfinished_lane: str = knob(
        "off",
        doc="What a subagent lane is told when it ends its turn while it still holds an open item and has recorded nothing it waits for (no question to the operator, no queued claim, no running gate, no `session decline`): `off` (default) nothing; `once` asks it, once per item, to finish or to record what it waits for. Needs a harness whose subagent-stop hook reaches the subagent (Claude Code), and its hook: run `ddflow hooks install --claude` after turning it on. A subagent is matched by the `--agent` name it claimed or renewed its lease with; one that cannot be matched is never asked.",
        choices=("off", "once"),
        strictest=("off", "a lane is never pushed past its own stop"),
    )
    loop_guard: str = knob(
        "honor",
        doc="How the harness's own loop flag (the descriptor's `[continuation] loop_guard`, a flag in the stop event's payload) is read: `honor` stops when it is set, so at most one forced continuation follows each stop the agent made itself; `count` counts it against `max_consecutive` instead (with `max_consecutive = 0` the guard is honored anyway: it is then the only bound).",
        choices=LOOP_GUARDS,
        strictest=("honor", "the harness's guard is never overridden"),
    )
    session_off_phrase: str = knob(
        "continue off",
        doc="What the operator says (as a whole prompt) to turn continuation off for the current session; every continuation prompt names it. `session_on_phrase` turns it back on.",
        check=_phrase,
    )
    session_on_phrase: str = knob(
        "continue on",
        doc="What the operator says (as a whole prompt) to turn continuation back on for the session after `session_off_phrase`.",
        check=_phrase,
    )
    check_quota: bool = knob(
        True,
        doc="Read the harness's declared quota (the quota profiles ddflow keeps) before continuing and stop at a pause. Only a limited profile is read; an unlimited or unknown one never pauses.",
    )
    quota_pause_at: float = knob(
        0.95,
        doc="The fraction of a quota window at which continuation stops (the quota decision's pause line).",
        check=_fraction,
    )
