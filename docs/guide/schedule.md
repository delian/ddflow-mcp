# Scheduled jobs: running, watching and trusting them

Jobs are defined with `ddflow schedule` (alias `ddflow jobs`); what fires one and what it does is
in [schedule-fields.md](../ddflow/schedule-fields.md). How a due job is run without a daemon is in
[schedule-tick.md](../ddflow/schedule-tick.md). This page is for watching them.

## What `ddflow doctor` says

One bounded section of `ddflow doctor` (and nothing when the project schedules nothing). Each finding is
one line carrying an owner, the command to run next and a dedupe key:

    schedule audit: stuck: claim audit@2026-11-24T09:00:00.000000Z by lane-3 via brief has had no outcome since ... [owner operator; next: `ddflow schedule tick`; key schedule:stuck:audit@...]

| Finding | Severity | Meaning | Next call |
|---|---|---|---|
| `stuck` | problem | a claim with no outcome past `[scheduler].claim_ttl_s`: its run never finished | `ddflow schedule tick` records it `interrupted` |
| `interrupted` | note | the newest fire of a job died unfinished | `ddflow schedule show <job>` |
| `orphan` | note | a claim is open for a job that is no longer defined, or is disabled | `ddflow schedule show <job>` |
| `clock` | problem | the wall clock reads behind the newest recorded fire by more than `[scheduler].clock_skew_s`: the tick fires nothing | `ddflow schedule tick --dry-run` |
| `paused` | problem | the job failed (or was interrupted) `[scheduler].pause_after_failures` times in a row; its occurrences are skipped, with the last reason | `ddflow schedule show <job>`; editing the job resumes it |
| `paused-until` | note | a person or agent paused the job with `schedule pause --until`; its occurrences until the instant are skipped and it resumes by itself | `ddflow schedule enable <job>` ends it now |
| `overdue` | note | a due occurrence is later than the job's grace and nothing has run it | `ddflow schedule tick` |
| `breaker` | note | an event trigger's circuit breaker is open | `ddflow schedule trigger show <id>` |
| `os-timer` | note | one-shot jobs wait for the next ddflow call and no OS timer is installed: reported `unavailable`, never `ok` (CTL-os-timers does not exist yet) | `ddflow schedule tick` from cron or a systemd timer |

The owner is the job's `owner`, else the agent that made the claim, else `operator`. The dedupe key is the
same for the same fault every time.

## Being told

List `schedule_alert` for an agent in `[wake].subscriptions` and the schedule tick delivers each finding
once through the selected `[wake]` sink (inbox, steer file, command, watch), with the finding's line as the
payload; delivery is recorded as `wake.sent`, which is also the dedupe. A tick delivers at most
`[scheduler].max_fires_per_tick` findings. Nobody subscribed: nothing is sent and nothing is recorded.

    ddflow config wake.subscriptions '{lead: [schedule_alert, approval]}'

## Last run, next run, history

`services/schedule_doctor.observe` answers, per job and without writing: state now, last run, next run,
how late a due occurrence is, the failures in a row and whether the job is paused, and the history -- the
last 20 fire records of the job (claimed, ran, failed, skipped, interrupted; the log holds all of them).
It is the one source for the `schedule list` and `schedule show` columns, as an `observed` object on each
row (`--json`), and both verbs append nothing:

    ddflow schedule list     one line per job: ... last 2026-11-24 09:00  next 2026-11-25 09:00  late 1.5h  3 failed  PAUSED
    ddflow schedule show ID  state, last run, next run, late by, failures in a row, the pause and its reason,
                             and the bounded history (newest last)

The list rows carry the same fields without the history (a `history_count` instead); `show` carries the
history. A paused job says why and that editing it resumes it; `ddflow doctor` carries the same findings.
## Pause until an instant

    ddflow schedule pause ID --until 3d [--reason WHY]                 a duration from now
    ddflow schedule pause ID --until 2026-12-01T09:00Z [--reason WHY]  an instant (the time grammar's `at`)

The job stays ENABLED: the tick records each occurrence before the instant `skipped(paused until X)` and, once
the instant has passed, writes ONE `schedule.updated` that ends the pause (`resumed`), after which the job
fires from its next occurrence. `list` shows `PAUSED until ...`, `show` says when it resumes, `ddflow doctor`
notes `paused-until`, and the pause echoes the next fire times from the end of the pause on. An agent may
pause a job or extend a person's pause, never end or shorten it; a person's `schedule enable ID` ends it
now. Editing the job keeps the pause; defining it again starts it unpaused. `pause` without `--until` is
still `disable` with a reason. MCP: `["pause","nightly","@until=3d","@reason=release week"]`.

`ddflow schedule run ID` (a manual run, under its own key `ID@manual-<instant>`, so the next scheduled
occurrence stays due) goes through the public `schedule_tick.fire_now`.

## From plain words: the `schedule` prompt

The MCP prompt `schedule` (`ddflow prompts get schedule`, or the client's slash command) turns the operator's
words into ONE spec of the closed time grammar, shows the next five fire times with `ddflow schedule preview`
and only then runs `ddflow schedule add`; it never invents a field, and says that a job an agent adds starts
disabled until a person enables it. Its examples are run against the grammar by
`tests/test_schedule_prompt_template.py`, so they cannot drift. A project overrides it with
`.ddflow/prompts/commands/schedule.md`.
