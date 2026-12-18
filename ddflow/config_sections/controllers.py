"""The `[controllers]` section: the registry of the control sessions of one clone.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


def _bool(v: object) -> str:
    return "" if isinstance(v, bool) else "must be true or false"


@declare("controllers")
@dataclass
class ControllersConfig:
    """Which control sessions the event log records, and how often each shows it is alive."""

    record: bool = knob(
        True,
        doc="Whether a ddflow call that wrote, and the session-start hook, register the control session that made it and record its sign of life (`controller.*` events: a stable id per harness session, declared coordinator or MCP connection, the lanes it called from, host and process). A read-only command writes nothing. Off records nothing; `ddflow lanes controllers` then shows only what is already on record.",
        check=_bool,
    )
    heartbeat_s: int = knob(
        900,
        doc="A registered controller records at most one sign of life in this many seconds; a new lane, a reboot or a new process is recorded at once. The throttle is kept in the git-ignored `.ddflow/local/controllers.json`, so a call inside the window does not read the event log. 0 records one after every call that wrote.",
        check=int_at_least(0),
    )
    lanes_kept: int = knob(
        16,
        doc="How many lane names (the newest) one controller's record keeps.",
        check=int_at_least(1),
    )
    reason_chars: int = knob(
        300,
        doc="Most characters kept of the reason given to `ddflow lanes retire` or `ddflow lanes handoff`. Secrets are redacted before it is stored.",
        check=int_at_least(1),
    )
    role: str = knob(
        "control",
        doc="What the session that makes these calls is: 'control' (default: it manages lanes), 'user' (a person's own agent session, which answers its own approvals) or 'worker' (a managed lane's session). Recorded when the controller registers. Set it per run with DDFLOW_CONTROLLERS_ROLE.",
        choices=("control", "user", "worker"),
        strictest=("worker", "a session that manages and approves nothing"),
    )
    user_asks_s: int = knob(
        3600,
        doc="How long after its last sign of life a user-run session (role 'user') keeps its approvals and questions to itself: another session's `wait --asks` does not report them and its `approvals ask` refuses them. 0 relays them like any other. A person's `approvals pending`, `approve` and `answer` always see them.",
        check=int_at_least(0),
    )
