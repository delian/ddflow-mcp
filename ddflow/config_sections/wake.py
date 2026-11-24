"""The `[wake]` section: how a coordinator or agent is woken by ddflow events (harness steer,
inbox, send-later, watch/monitor) -- the sink each machine offers (CO-wake-sinks).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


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
