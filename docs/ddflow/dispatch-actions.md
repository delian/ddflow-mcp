# The `dispatch@2` control-session action stream

`ddflow dispatch --json` returns one bounded, typed read model for a control session. It is the
same answer through MCP `ddflow_view action=dispatch` (and the compatibility `ddflow_dispatch`
tool), with `starts`, `moves` and `chains` retained beside the new `actions` stream. ddflow only
advises: it does not claim an item or start an agent while deriving the stream.

## Ports and adapters

No new port was added or assumed. `ddflow/core/dispatch_action.py` is pure protocol vocabulary;
`ddflow/services/dispatch/actions.py` is a pure composer over supplied actions, lane facts and
harness facts—it does not read a clock, a filesystem or the event store. `ddflow/api/dispatch.py`
reuses the existing `Config`/config-knob store, `adapters.clock` wall clock, `infra.log` ordered
event append/read + transaction lock, the existing `infra.fsio` atomic-write/fsync adapter for
derived lookup markers, `Path` kill-file checks, ordinary OS worktree/process types,
`services.lanes.owner`/`procowner` control-session ownership, `services.harnessreg.v2` descriptor
capabilities, `services.verify`/`ledger` re-derived completion evidence, the shared core clock
parser for freshness, and existing monitor/lease/launch-plan ports. The declared CLI/MCP surfaces serialize
the result; `dispatch.acted` and `dispatch.paused` are existing log-backed storage, not a new storage
service. There is no new launch, socket, daemon-scheduling or native-session-resume port. Online
inspectors may call MCP; offline local callers use the same event log and exact CLI routes without
network access.

## Actor and offline behavior

The current actor is the **control session**, per `D-autodrive-answers`. A later mechanical actor
consumes the same ids, caps and modes. The response says this explicitly:

```json
{
  "kind": "control_session",
  "native_session_resume": "not_assumed",
  "daemon_scheduling": "not_assumed"
}
```

There is no provider/model assumption and no guarantee that a daemon will poll again or that a
harness can reopen a native session. A refill can always fall back to its exact `ddflow claim`
and the ordinary scoped implement route. A stopped-lane `resume` points at the existing
`ddflow lanes resume` route; the caller must perform it through the capabilities its local
harness actually exposes. A harness descriptor's delegation, loop and keepalive facts appear on
an applicable refill action. Unknown facts are `unavailable`, not silently treated as supported.
All queue/lease derivation is local and works offline. A refused call remains `operator_unavailable`
or an approval question, never a simulated pass.

## Envelope and action schema

The top-level fields are:

| Field | Meaning |
|---|---|
| `schema` | `dispatch@2` |
| `state` | `work`, `waiting`, `blocked`, `paused` or `killed` |
| `tick_id` | `tick:<fingerprint>`; deterministic for one semantic stream |
| `fingerprint` | Stable digest of actions, peer scope, state and caps; render text and per-call deadlines are excluded |
| `unchanged` | True only when the supplied `since` fingerprint still matches |
| `actions` | Bounded `dispatch_action@2` rows |
| `actions_total`, `actions_omitted` | Accounting for the bounded derivation, including off/over-cap rows |
| `peers` | Read-only lanes belonging to other controllers |
| `actor`, `caps` | Actor assumptions and effective action/resume budgets, configured launch allowance and its remaining durable hourly count (`launches_remaining`) |
| `next_in_s`, `next_check_s` | Idle re-read advice, not a timer or daemon registration |

Every action has `id`, `verb`, `mode`, `state`, `lane`, `item`, `owner`, `why`, `evidence`, `actor`,
and `next_call`. `next_call.cli` and `next_call.mcp` are equivalent, exact routes. Queue monitor
actions retain their bounded deadline, remaining attempt budget and applicable `agent_action`.
Invoke `next_call.mcp` on the same repository-bound MCP server that returned the dispatch stream.
The CLI route carries `--repo` so it also works from a different shell working directory.
Pre-@2 `tool JSON-object` string MCP payloads and `{m, a}` aliases normalize to canonical calls
without dropping their arguments or sibling call instruction fields; omitted MCP arguments become
an empty object. A malformed MCP payload falls back to the matching generic action instead of
aborting the other actions.

A refill's optional `send.text` is truncated inside a closing `<ddflow-record>` fence, so item or
brief text cannot become an instruction outside that data fence. `send.chars`, `send.bounded` and
`send.truncated` are measured, never merely asserted. If the full event id/author fence does not
fit, a compact closing fence is used and `send.source` carries id/author separately. A cap too
small even for that fence returns empty text with `bounded=false`; a small limit is never silently
raised to a larger floor.

The verbs are:

| Verb | Source and exact behavior |
|---|---|
| `recover` | `orchestrator.monitor`: claim same/missing-holder work or use measured `recover --adopt`; unsafe/dirty cases ask |
| `complete` | Record an item that merged but was not completed |
| `resume` | Claim a clean paused item, or perform the advisor's existing stopped-lane route |
| `verify` | The ordinary `ddflow verify <item>` route; verification itself still reports failures/unavailability |
| `approve-relay` | Surface the exact existing approval id/digest/expiry plus visible waiting reason. Malformed/missing identity is rejected. The exact read-only route never invents a fresh approval, and ids let the control session avoid duplicate relays |
| `refill` | A ready item from the same `next`/monitor schedule and slot/conflict admission, assigned to an admitted template or the generic self/next fallback |
| `park` | The existing `ddflow lanes park <item>` route for an over-limit lane |
| `wait` | No admitted action: re-read later, with a named reason and no silent empty result; `act.wait=off` preserves the same non-executing reason with `mode=off` |
| `stop` | The hard kill file/disabled lifecycle stop; inspecting/clearing the stop is a person's act |

Advisor and monitor rows for the same lane/item are coalesced, not issued as competing recover and
resume actions. Both evidence records remain attached.

## Modes, caps and peers

`[dispatch] act.<verb>` is `auto`, `ask` or `off`:

- `recover`, `complete`, `resume`, `verify`, `refill`, and the non-mutating `wait` default to `auto`.
- `approve-relay`, `park`, and `stop` default to `ask`.
- `off` omits cost-bearing automatic/ask work and counts it under `actions_omitted`. `approve-relay` and `wait` keep a non-executing `mode=off` visibility row instead. A malformed approval remains `operator_unavailable` with a digest/next-call route rather than disappearing; a valid approval keeps its exact relay call. `dispatch.act.resume=off` omits and counts the resume action rather than inventing a manual instruction. Separately, `lanes.auto_resume=off` retains an ask-mode resumption for a person to perform rather than resuming automatically.

The caps are set by config file, `ddflow config`, or the existing configuration MCP route:

| Knob | Default | Effect |
|---|---:|---|
| `dispatch.enabled` | `true` | false drains new recover/resume/refill advice and refuses planned launching without killing running work; the independent stop and launch kill files retain their separate routes |
| `dispatch.verify_window_s` | `3600` | Completed items inside this window, in scope and still done, get an executable verify action through `services.verify.check` (at most `actions_max` completed rows and `verify_scan_limit` candidate probes); 0 disables this producer. Failures, unknown evidence and unavailable git remain honest |
| `dispatch.verify_scan_limit` | `32` | Distinct completed candidates inspected by `services.verify.check` per pass, independently of rows counted by `dispatch.actions_max`; 0 suppresses those checks only, not non-verify actions. Stale candidates still let a valid later completion appear within the configured budget |
| `dispatch.actions_max` | `8` | Automatic work *and waits* per pass (automatic work fills the cap first). Pending approvals and explicit person-only recovery/adoption questions stay exact and visible; passive zero-cap fallback preserves the established single manual route |
| `dispatch.resume_per_lane_h` | `2` | Durable per-item/lane recovery and resume attempt circuit |
| `dispatch.launches_per_h` | `4` | Global fresh-refill allowance in the last hour, measured from first acquisitions and fresh refills after a deliberate release. Recovery and resume use their own circuit. Legacy `starts` uses the same final allowance, cap and permissions |
| `dispatch.next_check_s` | `240` | Idle re-read delay in seconds. Use 1–269 for prompt cache reuse or 3600–86400 for infrequent cold reads. No timer is installed |
| `dispatch.send_max_chars` | `4000` | Maximum fenced send text, including the fence |

A zero launch allowance never admits an auto refill. The ready item instead carries an exact
person-only claim route, `waiting_operator` state and `launch_budget` evidence. The planner allocates
the allowance from its event-log snapshot to selected auto refills. Legacy `starts` shows their final
actionable items. The standalone `ddflow claim` route uses ordinary lease admission.
Permissions are evaluated before admission, so an `off` row or a resume with
`[lanes].auto_resume=off` turns an advisor RESUME into an `ask`, `waiting_operator`
instruction owned by `operator`; its `question`, `attempt_budget=1`, and `retry_after_s`
name the reason, remaining inspection budget and configured recheck interval. Exact
`ddflow lanes resume` CLI/MCP routes are unchanged. No automatic flight, worktree or
conflict capacity is spent and no executable legacy RESUME row is emitted. `act.stop=off` suppresses the generated
stop action, but the hard-stop exit 3 and reason remain. Wait-off uses the visible reason described above. An ask-mode monitor action has
`owner=operator` without changing its exact call.

A zero action budget produces a visible `operator_unavailable` manual route, not an empty success.
The fallback preserves the exact CLI/MCP call and question for a person but never copies the
original `agent_action` delegation.
At positive budgets all explicit adoption questions remain; the cap never starves a later person's
exact `ddflow lanes adopt` route. Automatic wait rows are admitted only in remaining automatic
capacity, with real over-cap rows counted by `actions_omitted`. Adoptable lanes' YIELD/NUDGE
observations remain non-executing legacy advice even when an unrelated person-only resume is visible;
they do not create wait/park actions or consume the cap that bounds admitted work and waits. A pending
approval never hides: `act.approve-relay=off` keeps a non-executing `mode=off` row with its exact identity and read-only route. Explicit `off` suppresses other defaulted work, not the operator's waiting evidence. Other controllers' lanes are listed only
under `peers`, never steered or counted as free capacity. The retained legacy `moves` projection
mirrors the final actions: `resume=off`, a required person-only resume/adoption, or a blocked owner
has no executable legacy RESUME row or rendered instruction. Allowed auto recover/refill/resume and
unrelated NUDGE/YIELD/park work retains its route and evidence. A live foreign, orphan or unowned launch
template likewise cannot supply a refill recipient, a verbatim claim, legacy start column or fenced
brief; an owned template or an owned control-session fallback is selected instead. If that same
controller label belongs to a live peer or an orphan, autonomous refill is withheld: the operator
receives an owner-inspection route, or the explicit epoch-checked adoption route for an orphan, with
no automatic claim or launch brief. An older label with **no owner record and epoch 0** does not
block an unrelated new refill; the new claim revalidates its own worktree. That exception is only
for a fresh independent item, never for resuming the old logical lane. Thus the same owner
classification controls every retained projection, not just steering moves. Lane chains still use
the existing `[lanes] chain_max_items` and token-budget cuts. While paused, no refill, resume or chain successor
is emitted.

## Idempotence and tick concurrency

Without `since`, an unchanged state returns the same action ids, so a caller can reconcile what it
already did. With it:

```sh
ddflow dispatch --plan --since '<the previous fingerprint>' --json
```

an unchanged response has `unchanged=true` and `actions=[]`. A different/unknown fingerprint is not
an error: it returns the current full stream with `unchanged=false`.

`--tick` additionally records `dispatch.acted` through the log's optimistic
`decide_then_append` guard: reservation and target-history checks happen outside the append lock
when possible, and it re-proves the mark before committing under contention. Every reservation,
conditional cleanup and done/pending/pause marker updates are serialized through the same append
transaction. **The successful decision's audit append and every final marker write occur inside the
lock yielded by that guard, including already-done ticks; an already-done tick adds no duplicate
audit.** Pause state is never copied from a captured pre-decision value after unlocking; its
bounded current checkpoint (or authoritative repair) is read again under marker finalization.
Marks retain the real per-shard lamport tail, so a larger shard with rewound history cannot be
accepted as proof of an audit or a fresh pause value. The durable audit append always precedes
done-marker publication. Concurrent ticks
for the same semantic fingerprint produce **at most one** audit event. The event carries
`fingerprint`, `tick_id`, `controller`, `state` and the action count.

`[dispatch].tick_attempts` bounds each tick's optimistic and guarded lease assessments (default 2;
allowed 1-8), independently of the hourly `resume_per_lane_h` budget. An unproved reservation
consuming those attempts returns `state=blocked` and never `dispatch.acted`.

Cold bootstrap and repair read a marked event snapshot outside the append lock. They publish
`paused.json` and `ready.json` in a transaction only if the shard mark still matches the snapshot.
A concurrent pause changes that mark and triggers a bounded retry. Warm pause checks for an
existing shard read only its appended bytes and the
preceding frame newline; a newly appearing shard contributes its new contents from byte zero.
A torn prefix or a file whose size changed during that read uses authoritative repair instead;
already-seen bytes are never reparsed just to discover a new pause flag.

A small derived index under `.ddflow/local/dispatch-state-v1` makes that lookup and
the pause-flag read bounded inside the writer lock: it carries a cheap per-shard size/lamport
mark. Because the logger is append-only, a normal heartbeat, claim or unrelated/new-shard write
advances the derived dedup/pause checkpoint without rescanning history or adding a second audit.
Only missing shards, rewind, invalid format or interrupted marker reservation take the authoritative
reconstruction/recovery path. Missing `.json` done-marker files are not proof of an unperformed
tick: matching authoritative `dispatch.acted` history recreates the derived marker without another
audit. A genuinely new stream reserves and appends once. This is cache state, not a second source
of truth. Each valid done marker includes an event id and a compact offset/length/digest locator. Warm done
verification re-reads only that exact record, even after unrelated appends; matching fingerprint and
cache marks alone are not proof of a completed audit. Legacy or malformed locators are repaired from
authoritative log bytes, never trusted as unaided proof. The ordered event log remains authoritative. An
interrupted tick reservation is reserved through `infra.procowner` process metadata (host, boot,
pid namespace, pid and start time). If the process cannot establish that identity, a fresh tick
revalidates the absence of an audit under the append lock and commits without a pending marker.
A pending marker cannot be removed merely because none of us
has seen its event yet: it must show a provably dead reserver, be resumable by that same process,
or already have an authoritative durable audit. Otherwise return exit 2 with `state=blocked` and
a bounded owner-inspection `wait` action (unless `act.wait=off`): it carries the pending-marker
reservation id and host/boot/namespace/pid/start reserver evidence, `retry_after_s`, one inspection
budget, and the read-only `ddflow lanes owners` CLI / MCP route. `lane`, `session` and `namespace`
are reserved for the physical reserver so this is inspectable, never an opaque hang. Unknown/remote
liveness is unavailable, not a safe duplicate or silent
wait. The blocked response has a distinct fingerprint derived from its inspection action. A tick
with that fingerprint in `--since` reassesses the reservation. If the same blocker persists, the
result remains at exit 2 with `unchanged=true` and `actions=[]`. After the owner finishes, the tick
returns the recovered full stream. The pending reservation still maps to the original semantic
stream for at-most-once audit. Audit is not
execution: claims, recovery and completion still revalidate their own
isolation, approval and lease
preconditions. Ordinary `--plan` is read-only. `--plan` is the explicit alias for the default mode;
no new `tick` command or MCP tool was added.

## Pause and hard stop

```sh
ddflow dispatch --pause       # replay-safe dispatch.paused=true; running work drains
ddflow dispatch --resume      # dispatch.paused=false; does not resume a native session
```

Pass one flag per call. The pause write happens only when the value changes. The newest flag is
global and replay-safe. A failed proof returns `blocked` and leaves the flag as it was. A failed
checkpoint write after a successful flag change reports the recorded transition and a `blocked`
stream. Both outcomes give a read-only wait action according to the configured wait policy.
`dispatch.enabled=false` has equivalent drain behavior without recording a flag.

Create `.ddflow/local/dispatch.stop` for the operator's hard stop. Dispatch exits 3 with
`state=killed` and at most one bounded `stop` action (`stop=off` omits it and reports one omitted
action); the kill-file reason remains visible. It never starts replacement work and never deletes
the file automatically. Configuration cannot override the kill file.

## Prompt and configuration examples

- “Show the bounded dispatch actions with exact calls, read peers without steering them, and make
  the ready fallback start refill work” → `ddflow dispatch --json`.
- “Run the tick, then re-read only if state changed” → `ddflow --json dispatch --tick`, followed by
  `--since` with the returned fingerprint.
- “Allow only two autonomous actions per pass and require approval before resume” →
  `ddflow config dispatch.actions_max 2` and `ddflow config dispatch.act.resume ask`.
- “Prompt for a local control-session tick” → `ddflow help swarm`.
