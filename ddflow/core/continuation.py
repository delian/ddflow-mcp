"""Stop or continue, when an agent stops: ddflow decides, not the agent (P-agent-parity.continuation).

One pure function over what the caller gathered (`Inputs`): the queue as this agent sees it (the
items it holds, the ready ones), the limits (a quota pause, an ask of this agent's still waiting
for the operator, the consecutive-continuation cap, the harness's own loop guard) and the mode.
It returns `Decision`: ``continue`` with the next prompt, ``note`` (mode ``ask``: the same prompt as
a suggestion, nothing forced) or ``stop`` with its reason. Every harness's emitter (a Stop-hook
block, a follow-up message, a plugin prompt, a driver re-invoke) reads the same decision.

Decision D-continue-default-plain-auto-2026-11-27 (operator): the default mode is ``auto`` and it
also picks the next READY item whenever the queue has work, interactive sessions included; the
guards are limits, never a scope. Every prompt names the one-step way to turn it off for the
session and the project.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, replace

MODES = ("auto", "ask", "off")
#: How a harness's own loop flag (Claude Code's `stop_hook_active`) is read: ``honor`` stops at
#: it (at most one forced continuation per operator turn), ``count`` counts it against the cap.
LOOP_GUARDS = ("honor", "count")
CONTINUE, NOTE, STOP = "continue", "note", "stop"
#: `Inputs.blocked` values that mean the lane's item ended (not a blocker to report).
ENDED = ("completed", "abandoned")


@dataclass(frozen=True)
class Inputs:
    mode: str  #: auto | ask | off, already resolved (session > harness > project)
    held: tuple[str, ...] = ()  #: open items this agent holds, most urgent first
    ready: tuple[str, ...] = ()  #: items ready for this agent now, in the scheduler's order
    quota_pause: str = ""  #: why a quota says pause, "" when it says run
    waiting: tuple[str, ...] = ()  #: ids of this agent's asks still waiting for the operator
    consecutive: int = 0  #: continuations already forced since the operator last spoke
    max_consecutive: int = 10
    max_waits: int = 10  #: stops allowed waiting on `background` subagents between operator prompts
    parked: tuple[str, ...] = ()  #: ready items left out: offered `max_reoffers` times, not taken
    loop_guard_active: bool = False  #: the harness says this stop follows a forced continuation
    loop_guard: str = "honor"
    off_phrase: str = "continue off"  #: what the operator says to turn it off for the session
    on_phrase: str = "continue on"  #: ... and back on (it also unparks)
    #: The one item a ddflow-launched (managed) lane is scoped to ("" = not a managed lane: a
    #: user-run session keeps the plain behaviour). Such a lane is never offered other items.
    scope: str = ""
    blocked: str = ""  #: a managed lane's recorded blocker (paused, blocked, parked) or ITS END (completed, abandoned), or ""
    final_sent: bool = False  #: the one final stop-and-report message was already sent
    #: The name a lane was called under when it is not the tree-derived default ("" = derived):
    #: every command the offer tells it to run carries it, or the lane would act, and claim, as
    #: the control session (B-subagent-lane-uses-control-identity).
    lane: str = ""
    #: The reason this agent recorded its decline with (`ddflow session decline`), "" = none in
    #: force. Folded by the caller: in force from the record until the operator's next prompt, or
    #: until the agent takes an item. In `decide` it silences only the READY offer, never held work;
    #: to `ask_unfinished` it is the lane's word for what it waits for, and ends the question.
    declined: str = ""
    #: Background subagents the harness's own stop payload reports still running (a descriptor
    #: capability, `[continuation] background_field`); 0 when none run or the harness declares none.
    background: int = 0
    #: stops already spent waiting on those subagents since the operator last spoke
    waited: int = 0


@dataclass(frozen=True)
class Decision:
    action: str  #: continue | note | stop
    reason: str
    prompt: str = ""
    item: str = ""  #: the READY item this offers (empty: held work, or no offer)
    final: bool = False  #: the one last stop-and-report message to a lane with a recorded blocker
    waiting: bool = False  #: a stop spent waiting on the harness's background subagents (counted)

    @property
    def forced(self) -> bool:
        return self.action == CONTINUE


def off_hint(inp: Inputs) -> str:
    """The one step that turns continuation off, said in every prompt it makes."""
    return (
        f"(ddflow continues the session while the queue has work. The operator can say "
        f"`{inp.off_phrase}` as a whole prompt to stop this for the session, or run `ddflow "
        f"config continuation.mode off --local` for the project. If you must not continue "
        f"(the operator said not to implement), record why with `{_ddflow(inp)} session decline "
        f'"<why>"`: offers of new work stop until the operator speaks again or you claim an item (an item you hold '
        f"is still continued: pause it with a note).)"
    )


def _limit(inp: Inputs) -> str:
    """Why no continuation may happen now, "" when none of the limits holds."""
    if inp.mode == "off":
        return "continuation is off"
    if inp.quota_pause:
        return f"quota pause: {inp.quota_pause}"
    if inp.waiting:
        return f"waiting on the operator: {', '.join(inp.waiting)}"
    if inp.loop_guard_active and (inp.loop_guard == "honor" or inp.max_consecutive <= 0):
        # with no cap of ddflow's own, the harness's guard is the only bound: never counted away
        return "the harness is already in a forced continuation (its loop guard)"
    if inp.max_consecutive > 0 and inp.consecutive >= inp.max_consecutive:
        return f"{inp.consecutive} continuations in a row (continuation.max_consecutive)"
    return ""


def _ddflow(inp: Inputs) -> str:
    """`ddflow`, or `ddflow --agent <lane>` for a lane that has a name of its own."""
    return f"ddflow --agent {shlex.quote(inp.lane)}" if inp.lane else "ddflow"


def _prompt(inp: Inputs) -> tuple[str, str]:
    """(reason, prompt) for the work there is, or ("", "") when the queue has none."""
    if inp.held:
        item = inp.held[0]
        return (
            f"{item} is still yours",
            f"Continue {item}: `{_ddflow(inp)} gate status {item}` names the next gate; finish it "
            f"through merge and complete, or pause it with a note if you cannot.",
        )
    if inp.ready:
        item = inp.ready[0]
        return (
            f"{item} is ready",
            f"The queue has ready work: claim {item} (`{_ddflow(inp)} claim {item}`) and drive it "
            f"through its gates, as `{_ddflow(inp)} next` offers it.",
        )
    return "", ""


def _scoped(inp: Inputs) -> Decision:
    """A managed lane: only its own item, never the queue's other ready work (B15de17e5f4). A
    recorded blocker (or a finished item) ends the offers after ONE final message that tells the
    lane to stop and report, so the blocker stays visible to the controller, no silent limbo."""
    if inp.blocked in ENDED:  # nothing left to report: no model call
        return Decision(STOP, f"{inp.scope} has {inp.blocked}; the lane is done")
    if inp.blocked:
        if inp.final_sent:
            return Decision(
                STOP,
                f"{inp.scope} has a recorded blocker ({inp.blocked}); the lane was told to stop",
            )
        text = (
            f"{inp.scope} has a recorded blocker ({inp.blocked}). Stop now: report the blocker "
            f"in your final answer and do not claim or start any other item."
        )
        if inp.mode == "ask":  # ask only suggests: no forced call, no latch
            return Decision(NOTE, f"{inp.scope} is {inp.blocked}", text)
        return Decision(CONTINUE, f"{inp.scope} is {inp.blocked}", text, final=True)
    if inp.held:
        reason, prompt = _prompt(replace(inp, ready=()))
        return Decision(
            NOTE if inp.mode == "ask" else CONTINUE, reason, f"{prompt} {off_hint(inp)}"
        )
    return Decision(
        STOP, f"{inp.scope} is not held by this lane and a lane is never offered other items"
    )


def ask_unfinished(inp: Inputs) -> Decision:
    """A subagent lane ends its turn: ask it once about ``held``, the items it holds, was not asked
    about before and has recorded no wait for (the caller leaves the others out). The harness's loop
    guard always holds here, whatever ``loop_guard`` says: this asks, it does not drive."""
    if inp.mode != "auto":
        return Decision(STOP, f"continuation is {inp.mode}")
    if why := _limit(replace(inp, loop_guard="honor")):
        return Decision(STOP, why)
    if inp.declined:
        return Decision(STOP, f"this lane said why it stops ({inp.declined})")
    if not inp.held:
        return Decision(STOP, "this lane holds nothing it was not asked about or does not wait for")
    item, dd = inp.held[0], _ddflow(inp)
    text = (
        f"You are ending your turn, but {item} is still yours and unfinished, and nothing says what "
        f"you wait for. ddflow asks this once. Do one of these: (1) go on: `{dd} gate status "
        f"{item}` names the next gate. (2) If something will wake you (your own background "
        f'command, a message), say what: `{dd} session decline "<what you wait for>"`, then end '
        f'your turn. (3) If nothing will, hand it back: `{dd} pause {item} --note "<where it '
        f'stands and what it needs>"`, and say so in your answer.'
    )
    return Decision(CONTINUE, f"{item} is unfinished", text, item)


def decide(inp: Inputs) -> Decision:
    """Stop, continue or note. Pure: the same inputs always give the same answer."""
    if inp.mode not in MODES:
        return Decision(STOP, f"unknown continuation mode {inp.mode!r}")
    if why := _limit(inp):
        return Decision(STOP, why)
    if inp.scope:
        return _scoped(inp)
    reason, prompt = _prompt(inp)
    if not prompt:
        if inp.parked:
            return Decision(
                STOP,
                f"the queue's ready work was offered and not taken, so it is parked "
                f"({', '.join(inp.parked)}); the operator says `{inp.on_phrase}` to offer it again",
            )
        return Decision(STOP, "the queue has nothing ready for this agent")
    # a scoped lane never reaches the two guards below: `decide` returned through `_scoped`
    if not inp.held and inp.background > 0 and inp.waited < inp.max_waits:
        # the harness says subagents of this session are still running: their completion starts the
        # next turn, so the session is waiting, not idle. Bounded (`continuation.max_waits`): after that many
        # waited stops since the operator last spoke (a hung subagent) the offer goes on
        return Decision(
            STOP,
            f"waiting on {inp.background} background subagent(s) the harness reports running",
            waiting=True,
        )
    if not inp.held and inp.declined:
        return Decision(
            STOP,
            f"this agent declined to continue ({inp.declined}); the operator's next prompt or "
            f"this agent's next claim lifts it",
        )
    text = f"{prompt} {off_hint(inp)}"
    offered = "" if inp.held else inp.ready[0]
    return Decision(NOTE if inp.mode == "ask" else CONTINUE, reason, text, offered)
