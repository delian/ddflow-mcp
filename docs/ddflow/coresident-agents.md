# Coresident agents: a user-run session and ddflow lanes on one host

A person may run an agent session of a harness (kilo, opencode, codex, claude, gemini,
hermes, ...) by hand while ddflow starts lanes of the same harness on the same host. The
envelope below is generic: it names no harness. Parent task: `HYB-coresident-user-agent`;
each point is a child task.

| # | Point | Child | State |
|---|-------|-------|-------|
| 1 | Capacity: slots count every consumer | `HYB-co-capacity` | this page, below |
| 2 | Plugin and hook scope: a user-run session is a user | `HYB-co-hook-scope` | section 2 below |
| 3 | Visibility: user-run sessions as read-only external rows | `HYB-co-visibility` | section 3 below |
| 4 | Isolation: lane HOME vs the user's HOME | `HYB-co-isolation` | section 4 below |
| 5, 6 | Lease arbitration, the user's own approvals | `HYB-co-ownership-approvals` | section 5 below |

## 1. Capacity

An endpoint (route) has slots: the route's `concurrency` fact, else `[schedule] resources`,
else `[lanes] endpoint_slots`. A ddflow lane holds one flock slot for its lifetime
(`services/lanes/capacity.py`). A session ddflow did not start holds no flock, so it was
invisible: a user-run Kilo agent on the same endpoint made ddflow launch a lane that
overran it, or the other way round refused with a bare `pool ep-lan-kimi full`.

Declare such consumers per route:

```toml
[lanes.external_consumers]
lan-kimi = 1     # my own kilo agent uses one slot of lan-kimi
```

They count against the pool like a lane: the scheduler sees less headroom, and a launch only
flocks `limit - declared` slots, so ddflow never plans or takes the slot the user's agent
uses. When a ddflow lane holds a slot too (2 slots, 1 declared), the refusal names both holders
and the way out:

```
pool ep-lan-kimi full: 2 of 2 slots busy, 1 needed; 1 held by ddflow lanes on this host,
1 by consumers ddflow did not start ([lanes.external_consumers] declares them); wait for one
to end, or raise [lanes] endpoint_slots (or the route's concurrency) if the endpoint serves more
```

When the declaration alone fills the pool (1 slot, 1 declared) waiting cannot help, and the
refusal says to lower the declaration or raise the limit instead:

```
pool ep-lan-kimi: 1 of 1 slots are declared as consumers ddflow did not start
([lanes.external_consumers], keyed by route name), leaving 0 for ddflow but 1 needed; lower
that declaration or raise [lanes] endpoint_slots (or the route's concurrency)
```

Slot files are host-wide (`$XDG_STATE_HOME/ddflow/lane-slots`), so lanes of other projects
on the host are counted under "ddflow lanes on this host".

Key it by the **route name** (`lan-kimi`), not the pool name shown in a refusal. The slot files
are host-wide but a declaration is config: set it in the user (host) layer so every project
on the host sees it; a project that does not see the declaration flocks the slot the user's
agent uses. When the declaration alone leaves too few slots, the refusal says waiting cannot
help and to lower the declaration or raise the limit.

Layers: this is service-layer logic (`services/lanes/capacity.py`, pure view plus the existing
`services/slots.py` flock port, no second slot implementation); the knob is a config section
read at the call sites (`api/` launch, pull and spawn run). No new port, no I/O added.

Not done here: observing undeclared consumers by process or connection scan. The count is
declared by the user; an undeclared session is still unseen by the slot probe.

## 2. Plugin and hook scope

One identity rule for every harness, plugin or command hook: a session with a `lane.launched`
note for its agent is a ddflow **lane** (`services/continuation.lane_scope`, merged
B15de17e5f4/Bd3bce6e4e2): scoped to its item, latched on a recorded blocker, never offered other
work. Any other session is a **user-run** session: it has no scope and no latch.

For continuation (the stop-time re-prompt of the project plugin and the Stop hooks) a user-run
session reads `[continuation] user_mode` over `harness_modes` and `mode`: `inherit` (default,
keeps decision D-continue-default-plain-auto-2026-11-27, so a person's session is continued as
before), `off` (never re-prompted), `ask` (a note only), `auto`. The session's own off/on phrase
still wins (the on phrase releases a session from `user_mode` `off` or `ask`, back to the project's
own mode; under `auto` there is nothing to release) and a lane never reads the knob. Set `user_mode = "off"` in the user layer to stop
ddflow re-prompting a person's own agent beside managed lanes.

Not changed: the pre-tool lease check applies to every session that holds a lease (the lease is the
single arbiter, `HYB-co-ownership-approvals`); a session holding none is judged by
`[locks].mode`. Default `off` for user sessions is NOT shipped: the operator's own control session
is also a user-run session until the controller registry (`CM-controller-registry`) can tell the
two apart.

### Declining a continuation (Bbaff62ba06)

An agent that must not start more work (the operator said "research only, do not implement")
records why with `ddflow session decline "<why>"` (MCP: `ddflow_session_note` with `decline` true
and the reason as `text`). The stop hook then makes no offer of new work: the record holds until
the operator's next prompt, or until the agent takes an item (its next lease), whichever is first,
so it is never a standing switch; it names its reason and who lifts it in the stop note. A
decline never stops an item the agent holds (pause that with a note) and a ddflow lane keeps its
own latch. It folds per agent from a `session.note` of source `continuation-decline`.

A harness whose descriptor declares `[continuation] background_field` (the stop payload key that
reports its still-running background subagents) makes an unscoped session with nothing held wait
while the payload reports any: their completion starts the next turn, and the wait ends as soon as
the harness reports none. It is bounded: after `continuation.max_waits` (default 10) waited stops since the
operator last spoke the offer goes on, and a new episode (none reported in
between) starts a fresh budget. A harness that declares no field is unaffected.

## 3. Visibility

`ddflow lanes` ends with an `EXTERNAL` section (and `"external": [...]` in `--json`/MCP): the
user-run sessions of known harnesses on the host. They are found by a process scan (Linux
`/proc`, same user): a process whose command name a harness descriptor declares in
`[detect] process_names` (a Node agent is recognised by its script name). Each row is the harness,
pid, working directory and, when a live lease's worktree contains that directory, the item and the
lease holder, so the control session sees an item or file glob a user agent works on before it
starts a duplicate. The lease stays the arbiter (`HYB-co-ownership-approvals`); this is the view.

Read-only by construction: nothing is signalled, written, or read from the session's home, config,
database or auth, and there is no control verb on a row. Not external: a registered ddflow lane
(its lane and supervisor pid, and everything below them), this session's own ancestors, a child of
a process of the same harness (one session), another user's processes. Elsewhere than Linux the
scan finds nothing.

Knobs: `[lanes] show_external` (default true), `[lanes] external_max_rows` (default 20) and
`[lanes] external_runners` (interpreter patterns whose script argument names the agent; default
`node`, `bun`, `deno`, `python*`).

Where there is no readable process table (macOS, Windows, a container or remote MCP server with
no host `/proc`) the rows are empty and the answer carries `external_note`: what is missing and
the next step (list the processes on the host that runs the agents, `ps -u $USER -o pid,comm,args`,
or run `ddflow lanes` there, and check `ddflow lanes owners` before claiming an item another
session may hold). `ddflow lanes` prints the same as an `EXTERNAL:` line, never silence; the lease
table still arbitrates. The scan sees the PID namespace ddflow runs in: in a container with a private PID namespace a session on the host outside it is invisible and no scan can tell (the rows are empty, the note is not shown), so run `ddflow lanes` on the host that runs the agents. Not done: a native probe for those hosts, and reading a harness's own
session store (an idle session with no process); a user session with no lease whose directory is
outside every leased worktree shows no item.

Layers: `adapters/procscan.py` is the `ProcTable` port and its default adapter (the one place that
reads the process table; page `docs/ddflow/adapters/procscan.md`, fake `FakeProcTable`, conformance
`tests/test_adapter_procscan.py`); `services/lanes/external.py` is pure over its snapshot;
`api/lane_views.py` composes it with the lane registry and the lease table.

## 4. Isolation

A lane runs with a private HOME under `.ddflow/local/lanes/<name>`, so an agent's config, session
store and login default to the lane's own directory. A variable that MOVES one of them would undo
that, so a lane does not inherit it from `[lanes] pass_env`:

- the XDG base directories (`XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`,
  `XDG_CACHE_HOME`, and `XDG_RUNTIME_DIR` with your session's sockets; a lane whose checks need
  your user service manager has to be given it on purpose);
- every harness's own variables, from its descriptor: `[mcp] home_env` and `[mcp] home_vars`
  (all harnesses, not only the one launched: a lane may start another agent). A project override
  can add names, never remove a shipped one.

The launch reports what it held back (the `prep_notes` of the `lane.launched` note). A person who
wants to share one on purpose names it in `[lanes] share_home_vars` as well as in `pass_env`; the
knob is operator-only, so a committed project file cannot widen it. What ddflow itself sets for a
lane (its temp root and cache under `[tmp]`, its private MCP home) is unaffected, and login files
are copied only with a person's consent (`[lanes] auth`).

The user's session needs nothing: lane homes are inside the git-ignored `.ddflow/local`, which no
harness searches, and a lane's own files are written there, not into the project.

Not covered:

- lanes are started as one-shot runs and set no server port; an agent server you point ddflow at
  (`[lanes] http_url`, operator-only) is used as configured;
- `ddflow lanes pty <lane> --cmd ...` and the `pty` transport run a command you choose with your
  own `HOME`; they are a terminal, not an isolated agent lane;
- a harness whose descriptor names no home variable is held to the XDG set only. Add
  `[mcp] home_vars` in `.ddflow/harnesses.d/<id>.toml`;
- an agent may read instruction files from the directories above its working directory.

Ports and adapters: `services/lanes/isolation.py` is service-layer logic. It reads the launcher's
environment through the existing `env` port and the harness descriptors through the harness
registry (`services/harnessreg`); it adds no port and no I/O of its own.

## 5. Leases decide, and a user answers their own questions

**Say which session is a person's own.** Start that agent with `DDFLOW_CONTROLLERS_ROLE=user`
(and its own `DDFLOW_AGENT`, so it is not the same agent as anything else in the tree). Its
controller registers with that role at its first write; `ddflow lanes controllers` shows it. The
role is recorded at registration and is not guessed: without it the session counts as a control
session. A session ddflow cannot identify (no harness session, declared coordinator or MCP
connection) is no controller, and nothing below applies to it.

**Leases.** The user's agent and the lanes use the same `claim`, `heartbeat` and `release`, and the
lease is the only arbiter between them. Both sides are told whose the other is:

- a refused `claim` adds `<agent> is a user-run session's agent (controller C-...)`, or names the
  lane or control session that holds it;
- the holder's `heartbeat` marks each waiting agent the same way.

**Approvals and questions.** A user-run session has a person, so its asks go to that person and no
other session relays them: `ddflow wait --asks` does not report them and `ddflow approvals ask`
refuses them elsewhere, and another session's brief leaves them out of its pending line. This lasts while the session was seen within `[controllers].user_asks_s`
(an hour by default; `0` relays them like any other). A session that retired, or has been silent
for longer, is relayed again, so no ask waits on a session that is gone. A person's own
`ddflow approvals pending`, `approve` and `answer` see and answer everything at all times. So do
`status`, `delta` and `status-report` when somebody asks for them. A periodic status report that
is delivered (sent, or kept for the next brief) leaves a user-run session's asks out, and they
send none early.

Not covered: a session is only as identified as its agent name. Two sessions writing under one
agent name in one tree are one agent to the lease; where two controllers have used one name, the
one seen last is taken as its owner.

Ports and adapters: the predicates are in `services/controllers.py` over the controller registry
fold; `api/controllers.py` binds them to the caller; `services/clientharness.py` names a client's
harness (moved below `api`). The clock port times the quiet window. No new port.
