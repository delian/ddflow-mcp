# Managed daemons: accepted staged scheduling architecture

Status: **ACCEPTED 2026-11-26**, for architecture only. Recording decision:
`D-sched-staged-path-2026-11-26`, extending `D-sched-no-daemon-r2` and related to
`D-daemons`. The operator selected **`Approve staged path (Recommended)`** in the
resumed `DM-amend-early` instruction. The exact answer is also recorded in session
`s20261126T190235-2918306#p0`; the decision event is recorder-attributed, not a signed
approval.

This document does **not** report a shipped daemon, enable a resident kind, install a
timer, launch an agent, or authorize a network/outbound action. Only this document and
append-only decision/research/session events belong to `DM-amend-early`.

## 1. Current behavior remains unchanged

Scheduling remains derived from the existing event log and its trigger remains
pluggable. The installed default is lazy/on-next-call, with
`[scheduler].tick = lazy|off`: `lazy` today and `off` the strictest fallback. Creating
or approving an architecture, descriptor, registration schema or adapter seam does not
install an OS timer, start a daemon or launch an agent.

There is one due evaluator, one health/recovery engine, one queue and one event log.
The staged path is another way to call the existing bounded `TK.run_due`/`ST.run`
runtime, not a second scheduler, health loop, queue, event store, SaaS or event bus.
The current `P-autodrive`/AD control-session chain keeps that core; a future adapter
must be reachable from the same chain rather than becoming a replacement service.

## 2. Staged ownership and the residence gate

Work remains with the existing owners:

1. `B-sched-emitters` owns scheduler artifact emission.
2. `ADP-scheduler` owns trigger registration, scheduler descriptors and missed-trigger
   facts, with the lazy adapter remaining the default.
3. Only after that task completes may a new owner claim `ADP-tick-runtime-adapters` to
   implement the data-shaped runtime boundary over `TK.run_due`/`ST.run`.
4. `DM-record`, `DM-policy` and `DM-lifecycle` retain the future daemon record, policy,
   supervisor and backend responsibilities. `B92`/`fix-paused-ownership` and
   `DX-lifecycle-automation` retain shared health/recovery integration and are not
   completed or mutated by this decision.

A resident scheduler or watcher requires **all** of the following before a separate
explicit enable act:

- `ADP-scheduler` complete;
- `B-sched-emitters` complete;
- `ADP-tick-runtime-adapters` complete;
- this amendment complete;
- required `DM-record`, `DM-policy` and `DM-lifecycle` record/policy/lifecycle work
  complete; and
- an owner-defined scheduler descriptor accepted through the `D-daemons` kind/policy.

The enable act is later and independent. It is not inferred from this approval, a
merged adapter, a descriptor file, a health record, a stale heartbeat or an existing
process.

## 3. Kind authority and process policy

Project configuration may eventually list only the harmless scheduler and watch kinds.
Serve and lane supervisor remain limited to operator/user/system/org provenance;
project configuration alone is insufficient. Hub mirror stays excluded until
`KB-mirror` supplies verified mirror semantics. No new authority to serve, launch
agents or mirror a hub is granted here.

The plain detached-child default, existing supervisor registry/backends and restart
cap of **3 restarts in a configured window** remain. Platform supervisor options stay
opt-in through their existing adapters. This amendment adds no supervisor registry,
pidfile implementation or restart engine.

## 4. Required runtime-adapter contract

`ADP-tick-runtime-adapters` is a local/fake conformance task, not daemon enablement.
Its smallest versioned boundary must provide:

- injected wall, monotonic and sleep clocks;
- registered bounded work and existing action budgets;
- stable, bounded `next_wake` results;
- per-occurrence idempotency;
- CAS owner/epoch fencing immediately before effects; and
- stable per-shard log checkpoints containing durable marks/cursors.

It must reuse the existing tick/stage behavior rather than copying policy into a
wrapper. The task needs no new OS timer, daemon, network call, native hook,
framework-only artifact or PID recovery to satisfy conformance. It must not hide
client dependencies, and it must not masquerade missing timer tests, an absent attach
capability or a surviving PID as live interactive resume.

Event subscription, native attach and native checkpoint are optional discovered
capabilities. `supported`, `unsupported` and `unknown` stay distinct. Unsupported or
unknown produces explicit `unavailable`: use bounded injected-clock poll/long-poll for
event waits, or no-resume for native handles. Never substitute a second writer or bus,
claim dropped events were replayed, infer a native session from a log line/PID, or
promise cross-host fencing that the backend cannot prove.

## 5. Offline, remote and failure semantics

Local/offline scheduler and watch work needs no new service. Remote/no-filesystem MCP
uses the existing structured local-agent action/instruction route, including expected
outcome and result-recording route; it must not claim machine-local effects it could
not perform. Each mode reports its actual capability and, where known:

- last successful scan and action, with age;
- owner and expected next call or `next_wake`;
- whether a live scheduler is actually known; and
- `unsupported`/`unknown` reasons and their bounded fallback.

`never scanned`, `stale`, `unsupported`, `scheduler offline`, `not present` and
`no resume` are not healthy, live or resumed. A stale heartbeat or durable log is not
evidence of a live interactive session. Missing CAS, checkpoint or subscription support
is unavailable, not silently emulated.

Every future helper path preserves `r-no-silent-limbo`: it has an owner and
resolver/resumer, a bounded action budget and deadline, and reaches a meaningful
terminal waiting state or an exact person decision with its visible id/digest/expiry.
Local process stop is not work-queue death. Start, stop, failure, restart and adoption
facts are logged honestly; silent success and silently healthy services are forbidden.

## 6. Four-way configuration and reversible migration

Every new interval, poll/backoff, restart/window, `next_wake` horizon,
queue/fan-out/list size, replay/log byte and cost/run cap must be bounded and
configurable through the actual supported routes:

1. the declared config file/layer;
2. the shared CLI config command;
3. one action on an existing low-surface MCP family; and
4. a plain prompt that the agent translates into that same command.

All four routes use the shared declaration and guarded config writer, not separate
configuration stores. Each change is logged and restorable. Do not claim a general org
override until `DM-record`/`DM-policy` identifies an approved `ConfigStore`/policy
source and proves its authority; the current port merely permits such a source.

Implementation must ship generated defaults/help/docs and an upgrade fragment. Its
migration contract must prove:

- before-settings behavior remains byte-equivalent, including lazy default and strict
  `off` fallback;
- no migration installs a timer, changes running-runner configuration or starts an
  agent/daemon;
- file, CLI, MCP and prompt tests cover enable followed by reversible disable;
- an operator can restore `off` or `lazy` without process/timer residue; and
- enable, disable and failure transitions remain visible in the event log.

## 7. Evidence and remaining gaps

| Source | Verified evidence | Constraint it establishes |
|---|---|---|
| `docs/ddflow/research/daemons.md`; merge `d1c02ddcd481` | 227 lines, 19,453 bytes; 76 selected tests and post-merge CI green; verdict PARTIAL | Reusable bounded engine/ports exist; general daemon readiness is refuted. External standards review was unavailable because external use was forbidden, never passed. |
| `ddflow/config_sections/scheduler.py` | `tick=lazy`, choices `lazy|off`, strictest `off`; existing tick budget, interval, fire, claim and skew knobs | Today remains no-daemon/on-next-call. New knobs must follow the same declaration path. |
| `services/ticks.py`; `services/schedule_tick.py` (as inventoried by DM-research) | Registered bounded `Tick` values, `FireRunner`, stage registry, occurrence claims and bounded passes | Reuse one execution engine; an OS scheduler or resident caller is not present evidence. |
| `adapters/clock.py`; `adapters/fakes/clock.py` | Wall, monotonic and sleep protocols plus real/fake implementations | Inject all three in new adapter paths; no real timer is needed for conformance. |
| `adapters/log_store.py`; concrete event-log implementation in DM-research | Port exists but generic CAS/stable checkpoint/subscription/bounded wait is incomplete | Extend local/fake semantics before considering remote wait; no replacement event log. |
| Lane/transport and Pty sources in DM-research | Existing ports and one specialized durable Pty supervisor; no generic durable native reattach | Capability-specific facts only; no PID-based resurrection or generic interactive resume claim. |
| `adapters/config_store.py`; `config_sections/_layers.py` | Current packaged/committed/local/environment overlays and one guarded writer; an org pack is a possible adapter, not a loaded universal authority | File/CLI/MCP/prompt reuse is mandatory; org override remains unproven until its source is approved. |
| Queue records read 2026-11-26 | `B-sched-emitters` and `ADP-scheduler` open; `ADP-tick-runtime-adapters` waits on `ADP-scheduler`; `DM-record` waits on this amendment | The adapter is not ready to claim yet. `DM-record` is the independent next daemon child after this amendment completes. |
| `fix-B92d56a6af6`; `DX-lifecycle-automation`; `DM-lifecycle` | B92 is live under `fix-paused-ownership`; lifecycle integration and daemon lifecycle retain separate dependencies | No ownership transfer, dependency mutation or lifecycle completion is implied. |

Neither the research nor the decision probes launched a daemon, OS timer or agent, or
accessed a network or credential. Current-main `adapters/tick_runner.py` is absent; its
future presence must not be represented as an already shipped adapter.

## 8. Next action and rejected shortcuts

After `DM-amend-early` merges and completes, `DM-record` may proceed under its own
owner. Independently, the next owner for the adapter chain must complete
`B-sched-emitters` and the other declared `ADP-scheduler` prerequisites, then complete
`ADP-scheduler`; only then may it claim `ADP-tick-runtime-adapters` for local/fake
conformance. No fixture or adapter implementation is duplicated in this decision lane.

Rejected alternatives:

- **Enable a resident scheduler now:** runtime boundaries, records, policy and lifecycle
  are incomplete.
- **Build another scheduler, health engine, queue, event bus or SaaS service:** the
  bounded core and event log already exist.
- **Require native hooks/framework artifacts or PID-based resume for conformance:**
  local/fake confirmation must work without them and unavailable must stay honest.
- **Rule out every future resident kind:** unnecessary; explicitly enabled harmless
  kinds remain possible only after every listed prerequisite and enable act.

The accepted result is a concrete staged architecture with disabled initial behavior,
not permission to invoke it.
