"""The `[wake]` section: how a coordinator or agent is woken by ddflow events (harness steer,
inbox, send-later, watch/monitor) -- the sink each machine offers (CO-wake-sinks).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ._docs import declare, int_at_least, knob

#: How an approval or question can be settled: what `[wake].approval_reasons` may name.
ASK_OUTCOMES = (
    "approved",
    "denied",
    "answered",
    "withdrawn",
    "revoked",
    "expired",
    "superseded",
)


def _outcomes(v: object) -> str:
    ok = isinstance(v, list) and all(isinstance(x, str) and x in ASK_OUTCOMES for x in v)
    return "" if ok else f"must be a list of {', '.join(ASK_OUTCOMES)}"


def _positive_seconds(v: object) -> str:
    """The `check=` of a timeout in seconds: a finite number above zero."""
    ok = isinstance(v, int | float) and not isinstance(v, bool) and 0 < v < math.inf
    return "" if ok else "must be a finite number of seconds above 0"


@declare("wake")
@dataclass
class WakeConfig:
    """A wake sink is a machine's way to surface one event to a person or agent. One port,
    `wake(target, reason, payload)`, delivers through the sink this config selects."""

    sink: str = knob(
        "",
        doc="Which sink delivers a wake: 'inbox' (a message to `inbox_agent`), 'command' (run `command`), 'watch' (a `ddflow lanes --watch` line on stdout) or 'steer' (a line to the harness steer file). Empty (the default) selects none: `wake` records `unavailable` instead of a sink the machine cannot honour.",
    )
    inbox_agent: str = knob(
        "",
        doc="The agent id the 'inbox' sink delivers to. Empty: a wake with sink 'inbox' records `wake.failed` (no recipient).",
    )
    command: str = knob(
        "",
        doc="The shell command the 'command' sink runs, with `{target}`, `{reason}` and `{payload}` substituted. The values never pass through the shell's parser: each placeholder becomes a reference to the environment variable `DDFLOW_WAKE_TARGET`, `DDFLOW_WAKE_REASON` or `DDFLOW_WAKE_PAYLOAD` (quoted for you, also inside the template's own quotes), so a value with `$(...)`, backticks, `;` or newlines is data and is never executed; a script may read those variables itself. Empty: a wake with sink 'command' records `wake.failed`.",
    )
    command_timeout_s: float = knob(
        30.0,
        doc="The longest the 'command' sink's command may run, in seconds; the run is killed and the wake records `wake.failed` ('timed out'). Its output is redacted and never recorded.",
        check=_positive_seconds,
    )
    steer: str = knob(
        "",
        doc="The steer file the 'steer' sink appends one line to. Empty: a wake with sink 'steer' records `wake.failed`.",
    )
    max_payload_chars: int = knob(
        2000,
        doc="A wake payload is cut to this many characters and its redact keys stripped before it leaves the machine, so a wake can never carry unbounded text or a secret. 0 keeps one character of last resort.",
        check=int_at_least(0),
    )
    subscriptions: dict = knob(
        factory=dict,
        doc="Who is woken for which event (CO-wake-events), as `{agent: [event...]}`; the event keys are `gate_end`, `approval`, `main_red`, `lease_released`, `suite_finished`, and `schedule_alert` (a finding of the schedule doctor, delivered once by the schedule tick). Empty (the default) wakes nobody: set it with `ddflow config wake.subscriptions '{coordinator: [approval, main_red, gate_end], agent: [gate_end, lease_released]}'`.",
    )
    new_ask: bool = knob(
        True,
        doc="Tell the control session that a lane filed a new approval or question: an inbox message of reason 'approval' to the agent that started the lane and to every `subscriptions` entry listing `approval`, each also woken through `sink` when one is set (never the stdout sinks 'watch' and 'monitor', which a filing does not write).",
    )
    approval: bool = knob(
        True,
        doc="Tell the agent that filed an approval or question what became of it, with an inbox message of reason 'approval' it reads at its next wait, watch, heartbeat or brief. The message names the request and the next command, never an answer's text. A standing rule's answer to the agent's own call, a request it withdrew itself and an approval it already spent send nothing.",
    )
    approval_reasons: list = knob(
        factory=lambda: list(ASK_OUTCOMES),
        doc="Which outcomes send that message: approved, denied, answered (a question), withdrawn, revoked, expired, superseded.",
        check=_outcomes,
    )
    approval_window_s: int = knob(
        86400,
        doc="Only an ask settled within this many seconds is still told to its asker, so an old log is not replayed as news.",
        check=int_at_least(1),
    )
    resume_ended: bool = knob(
        True,
        doc="Resume a supervised lane (`ddflow spawn resume`) that ended with its item unfinished and has not seen the outcome of its ask: when the answer lands, when the lane ends after it, and while `ddflow wait --asks` runs. Every refusal of a resume (spawn.enabled, max_resumes, template approval, caps) still applies and is reported.",
    )
