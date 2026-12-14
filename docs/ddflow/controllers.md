# Controllers

A **controller** is a control session: the agent session a person or a harness runs, which
launches and owns lanes. The registry records each one, so that a session with no lease is
still a known party.

## What exists now

The record kinds and the registry service (`ddflow/services/controllers.py`). **Nothing
registers on its own yet**: no command or hook writes these events until the wiring task
(CM-ctl-wiring) lands, with its verbs and `[controllers]` settings.

## Identity

The id (`C-` and twelve hex digits) is derived from the clone and from what binds the session:

| source | bound to |
| --- | --- |
| `harness` | the session id the harness itself keeps (its descriptor says where) |
| `declared` | the name declared in `DDFLOW_COORDINATOR`, for a harness with no session discovery |
| `mcp` | the MCP connection, when there is neither |

Nothing that changes with a restart or a context compaction is part of it, so the same session
keeps its id. A harness that gives a resumed conversation a new session id gets a new
controller; `controller.handed_off` is how one controller names its successor. The registry
reads that kind, but the service has no writer for it yet: the wiring task adds it with the
call that rotates a controller.

## Events

| kind | when |
| --- | --- |
| `controller.started` | first registration, or a session that had ended calls again |
| `controller.heartbeat` | a sign of life, throttled; at once from a new lane, a reboot, or (a discovered session) a new process |
| `controller.ended` | the session said it is over |
| `controller.handed_off` | it handed its role to another running controller; never revived |

The event log is the only truth. A registry entry (the fold of one controller's events) carries
the harness, the clone, the host and the process (boot id, pid namespace, pid, start time), so
whether a controller is still running, and whether it is one's own on this machine, can be
decided later. The start record names who it is. A heartbeat carries what that call observed, unchanged values
included; a fact it could not observe is empty and keeps the recorded value unless the call shows
another process.

## Bounds

A record names at most 16 lanes (the newest), and an end reason is kept to 300 characters;
both are arguments of the service, which the wiring task exposes as `[controllers]` settings.
Once a record is full, a new lane is written with the next due heartbeat rather than at once.

## Ports and adapters

| piece | layer | reaches the outside through |
| --- | --- | --- |
| `core/handlers/controller.py` | core | nothing (pure) |
| `services/controllers.py` | service | an `EventLog` (`infra.log`): the append-lock decide-then-append, which the narrower `log_store` port does not offer; the `Clock` port (`adapters.clock`, fake `FakeClock`) for the throttle, the `digest` port for the id |

The service reads no environment and no process table: the caller observes the session (with
`infra.procowner`, which is where `DDFLOW_COORDINATOR` and the harness's session files are
resolved) and passes the `Instance` in. No new port family is added.
