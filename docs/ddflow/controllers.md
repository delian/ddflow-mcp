# Controllers

A **controller** is a control session: the agent session a person or a harness runs, which
launches and owns lanes. The registry records each one, so that a session with no lease is
still a known party.

## When a session is recorded

A session is recorded by what it does, not by a registration step:

- a ddflow command or MCP call **that wrote something** registers it, or records a sign of life;
- the session-start hook registers it, so it is on record from its first moment;
- a read-only command appends nothing, and a person at a shell (no harness session, no
  `DDFLOW_COORDINATOR`, no MCP connection) is not a controller.

The sign of life is throttled (`[controllers].heartbeat_s`) from a small git-ignored file,
`.ddflow/local/controllers.json`, so a call inside the window does not read the event log.
`[controllers].record = false` turns the writer off. ddflow code run from a linked worktree
against its own primary checkout (code under test) writes nothing to the shared log.

## Commands

    ddflow lanes controllers        the running controllers; `--all` the ended and handed-off too
    ddflow lanes retire             this session is over (`--reason`)
    ddflow lanes handoff <id>       pass this session's role to another running controller

Over MCP they are `ddflow_lanes` with `view` = `controllers`, `retire` or `handoff` (the
successor in `lane`, the reason in `text`). `retire` and `handoff` act on the caller's own
controller only: there is no verb that ends or moves somebody else's.

## Settings

| knob | default | what |
| --- | --- | --- |
| `controllers.record` | true | whether calls and the session-start hook write the registry |
| `controllers.heartbeat_s` | 900 | at most one sign of life in this many seconds |
| `controllers.lanes_kept` | 16 | lane names one record keeps, the newest |
| `controllers.reason_chars` | 300 | characters kept of a retire or handoff reason (secrets redacted) |
| `controllers.role` | control | `control`, `user` or `worker`, recorded at registration |
| `controllers.user_asks_s` | 3600 | how long after its last sign of life a `user` session keeps its asks from other sessions' relays; 0: it does not ([coresident-agents.md](coresident-agents.md)) |

Launchers do not yet set `DDFLOW_CONTROLLERS_ROLE=worker` for the lanes they start, so a
managed lane's session is recorded with the default role.

## Identity

The id (`C-` and twelve hex digits) is derived from the clone and from what binds the session:

| source | bound to |
| --- | --- |
| `harness` | the session id the harness itself keeps (its descriptor says where) |
| `declared` | the name declared in `DDFLOW_COORDINATOR`, for a harness with no session discovery |
| `mcp` | the MCP connection, when there is neither |

Nothing that changes with a restart or a context compaction is part of it, so the same session
keeps its id. A harness that gives a resumed conversation a new session id gets a new
controller; `ddflow lanes handoff` is how one controller names its successor.

The `mcp` connection is named by the process that holds it open and handed to every process that
serves one of its calls (the worker of a long tool, the workers behind the shim), so they are one
controller. A claim writes an owner record only for a `harness` or `declared` session, so a
connection-only client has a controller and no owner record.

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

A record names at most `lanes_kept` lanes (the newest), and a reason is kept to `reason_chars`
characters. The local throttle file keeps 64 entries.
Once a record is full, a new lane is written with the next due heartbeat rather than at once.

## Ports and adapters

| piece | layer | reaches the outside through |
| --- | --- | --- |
| `core/handlers/controller.py` | core | nothing (pure) |
| `api/controllers.py` | api | observes the caller (`services.lanes.owner.current_instance`, the harness descriptors); the `Clock`, `digest` and `fsio` ports for the throttle file; the log's append hooks to see that a call wrote |
| `services/controllers.py` | service | an `EventLog` (`infra.log`): the append-lock decide-then-append, which the narrower `log_store` port does not offer; the `Clock` port (`adapters.clock`, fake `FakeClock`) for the throttle, the `digest` port for the id |

The service reads no environment and no process table: the caller observes the session (with
`infra.procowner`, which is where `DDFLOW_COORDINATOR` and the harness's session files are
resolved) and passes the `Instance` in. No new port family is added.
