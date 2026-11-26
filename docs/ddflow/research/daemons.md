# Daemon and tick-adapter research (DM-research)

Date: 2026-11-26. Scope: the operator's question whether scheduling, periodic work,
clocks, event tracking and native lane lifecycles are adapter-ready for future
daemon-driven ticks, and the wording needed by `DM-amend-early` before `DM-record` and
`DM-lifecycle`. Static probes began at main `d45524e4906f14cb392315e87d09163ef08e0c2e`;
every cited source path was then verified byte-identical through main
`e117fa5fb94a1befa91327359aceb8fb0addb934`. No daemon, OS timer, agent, network request,
credential read or native
session reattach was performed. No live PTY, launchd, tmux or container probe and no
package/uptime query was made.

## Verdict: PARTIAL, neither absent nor daemon-ready

The project has real ports and an unusually useful bounded runtime. An **external,
explicitly enabled driver can reuse that runtime**, but current main does not contain a
scheduler-driver port, a clock service that wakes work, aggregate next-wake data,
subscription-capable storage abstraction, or generic durable native-session reattach.
The safe design is therefore **one existing engine, called by an adapter**, not a second
scheduler plus another health loop.

“Shipped” below means the named local behavior exists now. “Protocol-present” means a
real seam exists but its current contract is insufficient for unattended driving.
“Not-yet-ready” means implementation work remains; it is not inferred from a registry
name or a planned queue item.

| Capability | Level | Verified current-main fact and remaining gap |
|---|---|---|
| Clock | **Protocol-present** | `Clock` supplies wall, monotonic and sleep, with real and fake implementations (`ddflow/adapters/clock.py:22-64`; `adapters/fakes/clock.py:15-48`). `TickEnv` injects it and the explicit API constructs it (`services/schedule_tick.py:82-99`; `api/schedule_tick.py:69-72`). Other paths still default to `time` directly. |
| Bounded tick execution | **Shipped** | Registered `Tick` values carry interval/budget/enabled predicates; due selection, per-machine claims, outcomes and pass budgets are implemented (`services/ticks.py:96-153`, `:204-313`, `:329-389`). Built-in registrations include flow sampling, merge integration and opt-in swarm launch (`:440-480`). |
| Scheduled jobs and stages | **Shipped** | `FireRunner` and ordered `STAGES` registries exist (`services/schedule_tick.py:170-177`); jobs register at `:565`, and `ST.run` executes one bounded pass (`:571-587`). This is an execution engine, not an OS scheduler. |
| Actual trigger/wake adapter | **Not-yet-ready** | `_load_fresh` opportunistically calls `run_due` (`api/_base.py:97-150`); lazy schedule ticks are throttled through the same registry (`api/schedule_tick.py:87-115`). There is no `SchedulerPort` on main and no aggregate `next_wake`. `ADP-scheduler` and `B-sched-emitters` remain open. |
| Health driver | **Not-yet-ready** | The health engine and explicit `health(run=True)` pass exist (`api/healthwatch.py:1-7`, `:38-75`), but `healthwatch.due` merely evaluates cadence (`services/healthwatch.py:613-629`). No default-on `health.*` tick registration or honest scheduler-liveness report exists in `services/ticks.py`. |
| Event storage | **Protocol-present** | `LogStore` exposes append/read/shards/snapshot/compact/blobs and a local adapter (`adapters/log_store.py:20-72`; `services/log_store.py:25-81`). It does not expose `decide_then_append`, marks/checkpoints, subscription or bounded wait. |
| Concrete local log coordination | **Shipped** | `EventLog` has per-writer shards, cheap per-shard marks and atomic decide-then-append retry semantics (`infra/log/_eventlog.py:157-279`). Approval/item waits poll those concrete marks using injected timer objects (`api/lifecycle/wait_approval.py:77-104`). A message bus is not drop-in compatible with this richer contract. |
| Lane and process transports | **Protocol-present** | `Lane`, `LaneHandle`, capabilities and registry exist (`adapters/lanes.py:29-38`, `:131-192`), as do `Transport` and local/PTY registration (`adapters/transport.py:30-71`). No generic attach/checkpoint operation or durable `LaneHandle` schema exists. |
| Native in-process handles | **Shipped, memory-bound** | Local transport keeps child objects in `_runs` (`adapters/transport_local.py:35-39`, `:50-76`, `:100-129`); process-headless `_Run` holds popen, condition, buffers, threads and native session data (`services/lane_headless.py:51-74`, `:274-335`). Loss of the owner is not proof that a native session can be reattached. |
| Specialized Pty supervision | **Shipped** | `PtyTransport` delegates to a detached supervisor and falls back to durable state (`services/lanes/transport_pty.py:1-13`, `:74-117`). Spec/state/log/lock files carry argv, owner, epoch, process identity and exit facts (`services/ptysup/spec.py:1-48`, `:122-147`). This is evidence for one backend, not generic interactive resume. |
| Upstream/file watches | **Shipped** | Watches are bounded stages of the existing schedule tick, record unavailable honestly, and use CAS before observation/proposal creation (`services/watches/__init__.py:1-17`, `:71-168`). They have no independent resident driver. |
| Loopback HTTP serve | **Not-yet-ready** | A stdio JSON-RPC server exists (`surfaces/mcp/_serve.py:32-48`, `:103-159`), but `P-remote.serve` (loopback HTTP/MCP) is open. No listening HTTP daemon was verified or started. |
| Hub mirror | **Not-yet-ready; unverified implementation** | `KB-mirror` is open and owns the future mirror kind. No `*mirror*.py` implementation was found in the source probe; its proposed reuse of search-index/sync machinery is not shipped evidence. No per-call mirror run was probed. |
| Generic daemon lifecycle | **Not-yet-ready** | `DM-record` and `DM-lifecycle` are open. Existing Pty/systemd support must not be renamed into their pidfile/restart/attach contract. |

## What the reusable runtime does—and does not—centralize

Wall time answers due/log timestamps; monotonic time answers deadlines and sleep
(`adapters/clock.py:1-10`, `:27-60`). The fake advances both or jumps wall alone
(`adapters/fakes/clock.py:35-48`). A resident driver therefore needs wall, monotonic and
sleep injection, not just `time.time` replacement.

Time is **not** centralized: `run_due` defaults both callables to stdlib
(`services/ticks.py:295-301`), health and queue planning read wall time directly
(`services/healthwatch.py:613-624`; `core/schedule/_plan.py:248-276`), as does lease
localization (`api/_base.py:124-129`). Inject the new adapter and affected health/wait
path; an unrelated repository-wide rewrite is neither claimed nor required.

Machine-local tick claims suppress overlapping command callers; scheduled-fire claims
use log CAS for occurrence idempotency (`services/schedule_tick.py:268-293`). Neither is
a distributed fence for an arbitrary remote effect.

`[health].interval_s` only defines when the explicit pass falls due
(`config_sections/health.py:33-36`). Default-on observation belongs in a bounded
`services.ticks.Tick` beside flow/merge/swarm, not only in `schedule_tick.STAGES`: lazy
scheduling skips that stage registry when no schedule/watch work exists
(`api/schedule_tick.py:79-103`). Observation and policy-gated effects remain separate.

`DX-lifecycle-automation` owns that open integration. Its roots are unfinished:
`fix-B92d56a6af6` remains running under live owner `fix-paused-ownership`. This research
neither adopts nor counts that work as shipped; a future driver must call the same
health/recovery core, not duplicate its findings.

## Per-kind need, benefit and risk

| Kind | What a call does today | What residence would buy | Decision and principal risk |
|---|---|---|---|
| Scheduler tick | Evaluates due work and runs bounded stages on explicit/lazy calls. | Idle firing after operator-enabled wake. | **Confirmed useful as an opt-in driver.** Cross-host duplicates still require occurrence CAS, owner fencing and idempotent effects. Owners: `ADP-scheduler` → `ADP-tick-runtime-adapters`; emitters: `B-sched-emitters`. |
| Watches (upstream/file) | Reads due sources with bounds; records observation/proposal. | Notices changes between sessions. | **Confirmed useful through the same driver.** Keep source consent/timeouts; stale is not unchanged. No second watcher loop. |
| Serve | Stdio MCP is shipped; loopback HTTP is open. | Persistent local endpoint without client-owned stdio. | **Not implementation-verified.** Ports, auth, request/rate caps and staleness remain; operator-only, `P-remote.serve`. |
| Hub mirror | No implementation verified; `KB-mirror` is open. | Fresh offline local replica. | **Unverified/no probe; excluded from enablement.** Stale/rollback snapshots, second writers and sync bounds need evidence first. |
| Lane supervisor | Headless/local handles are memory; Pty has durable supervision/log fallback. | Supported backend outlives its controller. | **Partial, backend-specific.** Avoid second owners, unbudgeted agents and simulated resume; operator-only and dependent on launcher/backend/native-arm work. |

The PTY evidence proves one durable supervisor, not a generic daemon lifecycle or
cross-supervisor startup policy. PTY, launchd, tmux and container behavior was not
runtime-probed; `CP-backend-tmux` is open, and tmux proves neither reboot survival nor
native reattach.

## Recommended shared seams

### 1. External driver calls the existing bounded runner

`ADP-scheduler` owns **who/when**: opt-in registrations, emitted/hosted scheduler
artifacts and missed-trigger state; its lazy default stays. `ADP-tick-runtime-adapters`
owns the data-shaped **how**: inject repository/config/log, clock, machine/owner, actions
and budgets into existing `TK.run_due`/`ST.run`, returning per-attempt outcomes and
bounded `next_wake` without sleeping, threads or copied policy.

Any separately enabled `P-daemon` driver is only another caller: no second due
evaluator, health engine, queue or event store. No live scheduler means stale/next-call
status, never a healthy-watch claim.

### 2. Extend `LogStore` locally before adding remote wait/subscription

Extend the existing port and local/fake implementations with:

- atomic decide-then-append/CAS and bounded retry/conflict semantics matching `EventLog`;
- a stable checkpoint containing the relevant per-shard mark and event identity/cursor,
  not just a process-local object or an assumed global offset;
- bounded tail/wait and optional subscribe, with explicit capability discovery,
  cancellation, timeout, replay and backpressure limits.

Preserve one-writer shard creation, append serialization, event IDs, Lamport ordering,
de-duplication, prefix verification and replay. Without CAS/stable checkpoints a remote
backend is unavailable for them, not a bus substituted for the log. Without subscription,
bounded injected-clock poll/long-poll may wake a conservative re-read; dropped events are
never “caught up.” Remote/no-filesystem/offline capabilities are descriptors, not
assumptions.

### 3. Add an honest durable native-handle contract

Keep `Lane.start/events/steer/stop/status` and `Transport.start/signal/observe/copy_*` as
the execution verbs. Add only the minimum versioned descriptor/operations needed by the
adapter task:

| Contract element | Required truth and fallback | Existing/future owner dependency |
|---|---|---|
| `capabilities(handle)` | Distinguish support, unsupported and unknown for observe, steer, attach, checkpoint and native arm/resume. `LaunchSpec.resume` currently means start with a session ID (`adapters/lanes.py:89`), not generic reattach. | `ADP-tick-runtime-adapters` defines conformance; each backend supplies facts. `CP-backend-iface` remains the planned single backend registry. |
| `checkpoint(handle)` | Return a durable, redacted descriptor only when the backend can prove it: lane/item, transport/target, native session reference, supervisor/boot/process identity as applicable, owner/epoch, log cursor and schema version. Otherwise explicit unavailable. | Actual backend owns serialization; Pty evidence comes from `services/ptysup/spec.py` and `transport_pty.py`. |
| `attach(descriptor)` / `aliveness` | Reconnect only to a real supported supervisor/session and revalidate owner/epoch. No resurrection from a bare PID, guessed session ID or old log line. Unknown is unavailable, never `running` or `resumed`. | `P-agent-parity.launcher`, `CP-backend-iface`, real native transport implementations; `AD-session-arm` owns later native arm/resume integration. |
| log/event cursor | Resume observation at a durable cursor with bounded replay; preserve Pty's state/log fallback. | Backend plus `P-remote.events` for generic follow; no new event log. |
| owner fencing | Every effect revalidates current owner and epoch immediately before acting. | Existing `lane.owned` CAS/fencing semantics (`services/lanes/owner.py:1-25`), then `DM-lifecycle` policy. `DM-lifecycle` adds only pidfile lock, restart/backoff and policy atop launcher/backend work—not a fourth registry. |

## Fencing, operating modes and honest stale state

One logical driver/kind needs one active owner lease with machine/clone identity, epoch,
heartbeat, deadline and a bounded stop. Acquisition/adoption and every externally visible
effect require CAS/fencing. A crashed peer's occurrence may be recovered only through
the same idempotency records; a live peer must not be stolen. The `.ddflow/local` tick
lock remains a machine optimization, not distributed ownership. Supervisor state,
controller ownership and scheduled-fire idempotency are separate records and must not be
collapsed.

Local offline scheduler/watch/health paths should work without new services. A remote
log or scheduler is optional and consent-gated; unavailable CAS/storage/native abilities
are reported and no alternate writer is invented. With no filesystem, the MCP server
returns the existing structured local-agent action/instruction route; it cannot touch
machine-local tick state or claim that a local supervisor exists. Offline status carries
last successful scan/act, age, owner, expected next call/next wake and whether a live
scheduler is known. “Never scanned,” “stale,” “unsupported” and “scheduler offline” are
distinct from healthy.

Every new interval, poll/backoff, restart/window, next-wake horizon, queue/fan-out/list
size, replay/log byte and cost/run cap must be bounded and configurable through file,
CLI, MCP and prompt routes into the existing configuration machinery. Current generic
config evidence is packaged defaults plus committed `.ddflow` and machine-local
`.ddflow/local` layers, with environment overlays and guarded CLI/MCP writes
(`config_sections/_layers.py:20-42`; `adapters/config_store.py:1-17`, `:40-63`). The
existing scheduler knobs already document tick budget, minimum interval, fire count,
claim TTL and skew (`config_sections/scheduler.py:26-60`).

A general organization override was **not verified**. `ConfigStore` names an org pack as
a possible second adapter, not a loaded default layer. Schedule-definition company
layers (`core/schedule_fields.py:48-52`) do not prove global config precedence. Thus the
old “every shipped default is org-overridable” requirement remains for `DM-record` /
`DM-policy` to satisfy with an actual source and authority proof; this document does not
mark it fulfilled. The chosen restart cap remains 3 within a configured window,
overridable only by the operator/org authority established in `D-daemons`.

## Proposed future amendment wording for `D-sched-no-daemon-r2`

This is proposal text for `DM-amend-early`, not a new decision and not permission to
start anything now:

> Scheduling remains derived from the event log and its trigger remains pluggable. The
> shipped behavior stays lazy/on-next-call, `[scheduler].tick = lazy|off`, with no timer
> installation, daemon start or agent launch by default. An operator may separately
> enable an owner-defined scheduler descriptor (normal config plus CLI/MCP/prompt
> authoring) whose adapter invokes the existing bounded `TK.run_due`/`ST.run` runtime.
> There is one due evaluator, one health/recovery engine and one event log; no repeating
> health engine or second scheduler is introduced by this amendment.
>
> A resident scheduler/watcher is allowed only after `ADP-scheduler`,
> `B-sched-emitters`, `ADP-tick-runtime-adapters`, this amendment and the required
> daemon record/policy/lifecycle gates are complete, and only through the D-daemons
> kind/policy and an explicit enable act. Project config may enable only the harmless
> scheduler/watch kinds. Serve and lane supervisor remain operator/user/system/org
> authority only; hub mirror stays excluded until `KB-mirror` supplies verified local
> semantics. The detached-child default, existing supervisor adapters and the restart
> cap of 3 in its configured window remain; all intervals, backoffs, list/log/replay and
> cost caps are bounded and configurable by file, CLI, MCP and prompt. General org
> override is claimed only where a real approved ConfigStore/policy source exists.
>
> The driver uses injected wall/monotonic/sleep time, registered bounded work, stable
> next-wake outcome, per-occurrence idempotency, owner/epoch CAS and stable per-shard log
> checkpoints. Optional subscription and native attach/checkpoint are capability-based;
> unsupported/unknown returns unavailable with a bounded poll or no-resume fallback,
> never simulated success. Local/offline, remote and no-filesystem modes report their
> actual capability and last/next scan. No scheduler is represented as live when it is
> stale or absent, and no native interactive reattach is inferred from durable logs or
> a PID.

## Remaining person choice and default-safe next actions

No further person answer is needed to accept this **research document**. One person
decision is genuinely required later at `DM-amend-early`: approve, narrow or reject the
proposed amendment. Enabling a resident kind subsequently requires its own descriptor,
owner and policy authority; it is not bundled with this research. The list of kinds is
not widened by this document.

Default-safe continuation is concrete:

1. `ADP-scheduler` waits on its declared prerequisites and implements no-daemon/lazy
   default plus opt-in descriptors, reusing `B-sched-emitters`.
2. `ADP-tick-runtime-adapters` then implements fake/local protocol conformance only:
   injected clocks, `next_wake`, idempotent runner calls, CAS/cursor/wait and explicit
   unavailable native handles. It does not launch a daemon or native agent.
3. `fix-paused-ownership` finishes B92; then the declared recovery roots and
   `DX-lifecycle-automation` integrate one health tick and honest stale/no-scheduler
   reporting without touching this research branch.
4. `DM-amend-early` presents the proposal above; after its accepted answer,
   `DM-record`/`DM-policy` prove records, config/authority and org claims, and only then
   `DM-lifecycle` composes launcher/backend/owner primitives. `KB-mirror`,
   `P-remote.serve`, `CP-backend-iface`, `P-remote.events` and `AD-session-arm` retain
   their named implementation responsibilities.

Research outcome: **PARTIAL**—confirmed reusable engine and ports, confirmed missing
runtime boundaries, refuted any claim that current main is already a generally
supervised, adapter-driven daemon system.
