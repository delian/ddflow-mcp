# The schedule tick (SJ-tick)

ddflow has no daemon (D-sched-no-daemon-r2). A scheduled job that is due is acted on by the NEXT
ddflow call, or by an external timer that calls `ddflow schedule tick`. One entry,
`services/schedule_tick.run`, serves both; `core/jobdue` does the due arithmetic
(D-schedule-semantics-2026-11-23), this module decides what to do with a due occurrence.

## Where it runs

| Call site | `via` | Notes |
|---|---|---|
| `ddflow brief` (not `--dry-run`) | `brief` | the SessionStart hook runs the brief, so this is the session-start path too |
| `ddflow session start` | `session_start` | |
| `ddflow merge` | `merge` | before the events are committed, so the claims ride the merge commit |
| `ddflow complete` | `complete` | likewise |
| `ddflow schedule tick [--now ISO] [--dry-run]` | `cli` | an external cron or systemd timer; ignores the throttle and `[scheduler].tick = off` |

The automatic call sites (`api/schedule_tick.lazy`) never raise, cost nothing on a repository with no
job that has an action and no trigger, and otherwise go through the `schedule.tick` row of
`.ddflow/local/ticks.json` (`services/ticks`): one tick per machine at a time, at most one per
`[scheduler].tick_min_interval_s`, cut after `tick_budget_s`. Read verbs (`schedule list|due|show`)
append nothing.

## What one tick does

1. **Recover.** A claim with no outcome past `claim_ttl_s` becomes `schedule.fire.finished
   outcome=interrupted`; its occurrence is done and is never fired again.
2. **Check the clock.** A wall clock reading more than `clock_skew_s` behind the newest recorded fire
   fires nothing and says so. A jump forward is one coalesced run per job.
3. **Evaluate** every job that has an action (a `[cadence]` pass is a reminder for `ddflow cadence`,
   not a job to fire): calendar and counted kinds, run key, jitter, missed policy, needs.
4. **Decide the condition.** A job with a `when` ([job-when.md](job-when.md)) is decided after the runner,
   pause and overlap checks and BEFORE the claim: true goes on; false records nothing and leaves the
   occurrence due (the report row says `condition-false`), so a later tick fires it once the condition
   holds -- still judged by the job's grace and missed policy: an occurrence whose condition stays false
   past its grace is recorded `skipped` (late) under a `skip` policy, as any late one is; a condition that cannot be decided is recorded `skipped(condition unavailable: ...)` once per
   key and never fires. The conditions' facts reuse the events the stage already read for its state (no second read of the log) and read main's state at most once per tick.
5. **Claim, run, finish.** For each due occurrence: `schedule.fire.claimed` (keyed on job + scheduled
   instant) is appended under the log's append lock BEFORE anything runs; a second session finds the
   key taken. The runner for the job's action kind runs; `schedule.fire.finished` records its outcome
   and a `ran` or `failed` run also writes `cadence.ran` under the same key.
6. **Event triggers** are evaluated in the same tick (`trigger.fired` files their items); a pass that
   decides nothing records nothing.

Per occurrence the outcomes are `ran`, `failed`, `awaiting_approval`, `unavailable` (a runner's),
`skipped` (late past its grace under a `skip` policy, overlapped, paused, or a condition that cannot be
decided) and `interrupted`. A skip is recorded once. The report rows `would-fire` (a dry run),
`no-runner`, `blocked` and `condition-false` write nothing.

## Pause until an instant

`schedule pause JOB --until X` sets `paused_until` on the job (it stays enabled). Before X each due occurrence is
recorded `skipped(paused until X)`; on the first tick after X the stage writes ONE `schedule.updated`
(`resumed`, clearing `paused_by`; decided under the append lock so two sessions write one) and the job fires
from its next occurrence. X itself is kept, so an occurrence scheduled inside the pause that a later tick
judges (within its grace) is still skipped, never run late; and the claim re-checks the pause under the
append lock, so a pause recorded after the tick read the state wins over its claim. `paused_until` is not part of the definition digest, so a pause does not reset a failure streak.

## Auto-pause

`[scheduler].pause_after_failures` (default 3) failed or interrupted fires of one job in a row pause it: its
next occurrences are recorded `skipped` with the reason ("paused after 3 failed fire(s) in a row, last: ...")
and nothing is claimed. A fire records the digest of the job's definition, so the streak belongs to ONE
definition: editing the job resumes it, as does a run that succeeds. 0 never pauses. The doctor reports a
paused job as a problem ([the schedule guide](../guide/schedule.md)).

## Overlap, caps, budget

* `overlap = skip` (default): not started while the job, or a job it conflicts with (a shared
  `concurrency_group` or overlapping `scope_globs`), has a live claim. `queue_one` leaves the
  occurrence due for a later tick; `replace` needs a runner that can cancel and skips; `allow` ignores.
* `[scheduler].max_fires_per_tick` and the hourly cap `[triggers].max_fires_per_hour` (job claims and
  trigger fires count together) stop the pass; the report's `stopped` names which. The rest stay due.
* The tick has a time budget (`tick_budget_s`); a runner is told how much is left.

## Runners and stages (the seams)

* `schedule_tick.RUNNERS` maps an action kind to a runner `(FireCtx) -> FireResult`. SJ-actions
  registers them. With no runner for a job's action the tick claims nothing and reports `no-runner`,
  so an occurrence is never consumed by a tick that could not run it.
* `schedule_tick.STAGES` is the ONE dispatch: `jobs` (here), `triggers` (`api/schedule_tick`); wake-up
  delivery (CO-wake-fire-wiring) and bound moments (SJ-moments) register theirs the same way.

## Alerts

The `alerts` stage tells the agents subscribed to `schedule_alert` in `[wake].subscriptions` about each doctor
finding once, through the wake sink (`services/schedule_doctor.alerts_stage`).

## Knobs

`[scheduler]`: `tick` (`lazy` | `off`), `tick_budget_s`, `tick_min_interval_s`, `max_fires_per_tick`,
`claim_ttl_s`, `clock_skew_s`, `pause_after_failures`. `ddflow config --set scheduler.tick off` stops the automatic tick.

## Since when a job's times count

- A **recorded** job counts `in` and an `every` without an anchor from the last time it was enabled or its
  triggers changed. The due instant of `in` is stored in that event, so the time a command echoes is the
  time it runs. Any other edit leaves the clock running.
- A job in a **file** counts from the first tick that saw it, recorded once as `schedule.seen` with the
  agent; changed triggers are a new sighting. Nothing scheduled before it runs: a new yearly `cron` waits
  for its next date, and an `at` that had passed is reported `unavailable`. The record is written also for
  a job without an action; with `[scheduler] tick = "off"` only `ddflow schedule tick` writes it. Enabling
  a file's job again with the same triggers does not start its clock again.
- A one-shot that is overdue because nothing ran ddflow meanwhile runs once at the next tick, and its
  record says how late it was. Past `expires_at` it does not run: one `skipped` record says so.

## Who made a job, and who ran it

`ddflow schedule show ID` answers from the log; `--json` has the same under `observed`:

- **created** and **changed**: when and by whom, and which fields the last change touched. For a job in a
  file the log does not know who wrote it. With a time trigger it shows the first tick that saw it, and the
  first that saw its present triggers; the list then says `first seen by`, never `made by`. Triggers changed
  back to earlier ones, or not yet seen by a tick, show no time. Only the first sighting of each set of
  triggers is recorded, so after changes to and fro the row is older than the last change. Without a time trigger no tick records it,
  and the row says so. A `[cadence]` pass is a setting; nobody is on record for it.
- **history**, newest last: when each occurrence was due and started, its outcome, who ran it, how long it
  took and through which call (`via`). `last_fire` is the newest one; `schedule list` shows it too.
- A run without an outcome shows its age against its limit (`[scheduler] claim_ttl_s`). Past the limit it
  reads `no outcome after`, and the next tick records it `interrupted`.
