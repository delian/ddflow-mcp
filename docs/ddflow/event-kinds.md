# Event kinds

Every event kind ddflow folds is a `[[kind]]` table in `ddflow/templates/events/<owner>.toml` —
one file per OWNER (the subsystem that writes and folds the kinds). A new kind is **one new file
(or one new table)** plus its handler in `core/model.py`: the registry discovers it by a sorted scan
of the owner files (`core/eventkinds.py` → `load_dir`, sorted owner files, a duplicate kind name
raises), and the surfaces that used to be hand-kept DATA lists are DERIVED from those declarations
(so none of the shared DATA files below is edited — the handler is the one code edit):

- `EVENT_KINDS` — the registry itself (`core.eventkinds.EVENT_KINDS`);
- `tests/fixtures/event_kinds.json` — the field-schema snapshot, from each kind's `fields`;
- `core/redact/log.py` `LOG_TEXT_FIELDS` / `LOG_VERBATIM_FIELDS` — from each kind's `text` / `lookup`;
- `tests/test_coherence_coverage.py` `CHECKED` / `coherence_exempt` `EXEMPT` — from each kind's
  `checked` / `exempt`.

## The `[[kind]]` schema

```toml
[[kind]]
name = "lease.waiting"
doc = "Who waits for which files and why."        # one trimmed line, one full sentence, no |
retention = "keep"                                # optional: keep (default) or compact
v = 1                                             # optional: equals `core.upcasters`'
fields = { holder = ["str"], on = ["list"], reason = ["str"] }  # each field's observed JSON types
text = ["reason"]                                 # free-text fields: redacted on the committed log
lookup = { holder = "an agent id compared" }     # a field looked up or compared, and why
checked = "items.task_add"                        # OR exempt = "why the kind files no checkable text"
```

`checked` and `exempt` are mutually exclusive; every kind the fold handles is one or the other,
except the `gate.<outcome>` RECORD kinds, which are exempt as a family by name. `text` and `lookup`
fields are members of `fields` (the example's `reason` is declared in `fields` above).

## New-kind recipe

1. `scripts/event_kind.py add <kind> --why "What it records." --field ... --text ... --lookup ...
   --checked ...` (or `--exempt ...`) writes the `[[kind]]` table to the owner file AND the upgrade
   fragment — nothing else declares the kind: the fixture, the redaction tables and the coherence
   classification derive from this table. (Hand-writing the table instead also means hand-writing
   the `unreleased/event_kind_added.<kind>.toml` fragment — `add` refuses a kind that already
   declares itself.)
2. Write the handler in `core/model.py` `HANDLERS` (code only you can write).

The contract is pinned by `tests/test_event_kind_discovery.py`: the fixture, the redaction tables
and the classification regenerate from the declarations byte-identically, and a throwaway kind in a
temp dir is discovered without editing the former shared files.

## Scheduled job records

`schedule.defined`, `schedule.updated` and `schedule.removed` (owner `jobs`, `templates/events/jobs.toml`,
fold in `core/handlers/jobs.py`) carry a job's definition. Besides the legacy fields (cadence, needs,
scope_globs, mode, budget ...) a definition may carry `triggers`, `when`, `action`, `tz`, `on_gap`,
`on_fold`, `misfire`, `grace_s`, `overlap`, `retry`, `timeout_s`, `expires_at`, `max_runs`, `limits`
and `owner` (SJ-fields; [schedule-fields.md](schedule-fields.md)). `layer`, `locked`, `origin` and
`definition_hash` are derived and never in an event: the fold copies only the declared fields.

## Fire records

`schedule.fire.claimed` and `schedule.fire.finished` (owner `jobs`, fold in
`core/handlers/schedule_fires.py`, writer `services/schedule_tick.py`) are the ledger of one occurrence
of a scheduled job: claimed BEFORE it runs, finished with an outcome. See
[schedule-tick.md](schedule-tick.md).

`schedule.seen` (same owner, fold and writer) says when a tick first saw a job that a file in
`.ddflow/schedules` defines, or that file with other triggers: `now`, the due instant of each `in`
trigger (`due`), and, as the event's agent, whose tick it was. Such a job has no other creation time.
`schedule.defined` and `schedule.updated` carry `due` as well when they start a job's clock.

## Lane run records

`ddflow/templates/events/lane.toml` (owner `lane`, fold in `core/handlers/lane.py`, writer
`services/lanes/ended.py`) declares the records of a launched lane's run:

- `lane.ended` — one record per run end, written through `Launched.end_record` /
  `ended.record` (off with `[lanes] end_record = false`). No supervisor loop calls it yet
  (`AD-launch-handle-guard`), so today a run that ends records nothing until one does. Payload: `lane`, `item` (also the event subject, so `ddflow
  metrics swarm` sums `cost_usd` per item), `harness`, `model`, `route`, `class`, `exit_code`
  and `exit_meaning`, `limit` and `reset`, `session`, `tokens`, `cost_usd`, and the counters
  `events`, `skipped`, `dropped`. `exit_code`, `tokens` and `cost_usd` are null when the lane
  reported none: unavailable is never 0.
- `host.restarted` (subject `host`) — a machine restart the boot id proved, written ONCE per boot by
  `ddflow health --run` (`services/restart_settle.py`, off with `[restart] settle_lanes = false`):
  `previous` and `boot_id`, `boot_time`, `detected_at` and the `lanes` that died with it. Folded
  into nothing. Each such lane (registry `running` or `starting`, started before the boot) also
  gets a `lane.ended` of class `transient`, its lease is released so the item is ready again and a
  resume keeps the same holder identity, and the claim is not counted as a failure.
- `lane.budget_warned`, `lane.budget_stopped`, `lane.cap_unenforced` — the records the runtime
  budget stop (`services/lanes/budgetstop.py`) hands its `record` callback.

The `class` is a closed vocabulary (`ended.CLASSES`): `ok`, `launch_failed` (binary or key
missing), `refused` (admission said no), `auth`, `quota_limit` (limit and reset text kept),
`model_unavailable` (an error event matching `[lanes] end_model_patterns`, e.g. a 404), `crash`,
`idle_timeout` (a lane silent past `[lanes] run_idle_s` or running past `run_wall_s`: the supervisor's watchdog stops it), `lease_lost`, `budget_stopped`, `permission_stall`, `operator_stopped`,
`unguarded` (a full-access lane whose client did not run ddflow's guard: the supervisor stops it),
`no_result` (exit 0 with no settled event), `unchecked` (the end could not be read) and
`transient` (exit 75, sysexits EX_TEMPFAIL, the convention Hermes uses for "requeue me": the
code is `[lanes].transient_exit_code`, a descriptor can add more with `transient` in its
`[headless].exit_codes`, and a supervisor that knows a recorded restart killed the lane passes the
`transient` signal). A transient end releases the lane's lease so the item is ready again, and
`repeat_claims` does not count that claim as a failure; `[loops].max_transient_per_item` still
bounds a loop of them. The supervisor-only classes arrive as `signals` to `ended.classify`; the rest come from the status.
`ddflow lanes` shows `stopped (<class>)` instead of "reason unknown" and `ddflow lanes advise`
maps the class to the move; `ddflow lanes ended` (MCP `ddflow_lanes`, `view=ended`) lists the
records, newest first.

## Lane owner records

`lane.owned` (same file, fold in `core/handlers/lane.py`, writers `services/lanes/owner.py`): a
control session became a lane's owner at an epoch. Payload: `lane`, `epoch`, `via` (`claim`,
`heartbeat` or `adopt`), `session`, `boot_id`, `pidns`, `host`, `pid`, `start` (the owner's process life),
`prev_epoch` and `prev_session`, plus `harness` (the owning coding agent, "" when it cannot be told)
and `clone` (the owner's clone id) and `controller` (the id the controller registry mints for that
session, "" when `[controllers] record` is off; see `controllers.md`). Written by `ddflow claim` and `ddflow lanes adopt`; read by
`ddflow lanes owners` and the stale-owner fence. See `lane-owner.md`.

## Lane resume decisions

`lane.resume` (same file, fold in `core/handlers/lane.py`, writers `services/resume_plan_act.py`): a
control session's decision about resuming a lane at session start. Payload: `lane`, `item`,
`class` (`RESTARTED_BOOT`, `DEAD_OWNER_ORPHAN`, `LEASE_EXPIRING`, `FINISHED_UNMERGED`,
`DIRTY_TREE`), `epoch` (the owner epoch it saw), `mode` (the `[recovery] session_start` value in force: `propose` or `auto`), `outcome`
(`proposed`, `started` or `skipped`), `reason` and `session`. `started` means `auto` adopted the lane
(`lane.owned` via `adopt` follows); an identical decision of the last hour is not written again.
Read by the per-lane hourly cap (`[dispatch] resume_per_lane_h`) and the plan. See `resume-lanes.md`.

One kind with an `outcome` field stands for the three events of the design (`resume.proposed`, `resume.started`, `resume.skipped`): filter on `outcome`.

## Control-session dispatch records

`dispatch.paused` (owner `dispatch`, writer `api/dispatch.py`) is the replay-safe drain flag:
`paused` and `controller`. `dispatch.acted` is one tick audit per semantic `fingerprint`, with
`tick_id`, `controller`, `state` and the action count. Both folds deliberately keep no duplicate
state: pause derives from the newest ordered event, while tick idempotence reads the audit
fingerprints under the same append lock. See [dispatch-actions.md](dispatch-actions.md).

## Parked lanes

`lane.parked`, `lane.resumed` and `lane.discarded` (`templates/events/parking.toml`, fold in
`core/handlers/parking.py`, writers `services/parking.py` from the lease-end sites in
`services/leases/claim.py` and `lifecycle.py`): a lane that lost its lease with work attached, the claim
that took it back, and a person giving it up. `lane.parked` carries `holder`, `branch`, `worktree`,
`reason`, `cause` (`break`, `expiry`, `forced`, `person`), `restore` (`kind`, `target`, `at`), `gates`,
`commits` and `dirty` (each capped, the rest a count). See `parking.md`.
