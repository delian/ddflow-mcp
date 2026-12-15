# The periodic status report

While work runs, ddflow builds a status report every hour, itself, from the event log. No
model is called. It is on by default.

```
ddflow status-report              # the report now; changes nothing
ddflow status-report --if-due     # only when due (for a timer); exit 2 otherwise
```

Over MCP it is `ddflow_job action=status_report` (tool `ddflow_status_report`), with `if_due`.

The report is the sections of [`ddflow delta`](delta-report.md) (approvals and questions,
operator queue with its count, main, lanes, recoverable work, due and failed jobs, progress,
new bugs, changed rules and decisions, cost) covering the time since the last report. Progress
is always in it, changed or not. A value nobody measured reads `unavailable`, never zero. A
section that waits on a person is moved to the front. Reports missed while nothing called ddflow
merge into one. When no requested section can be read (only unknown names in `sections`), the
command exits 2, nothing is delivered, and the clock and the unread report stay as they were.

## When it is due

- every `interval_s` while a lease is live or a job is running (`while_idle` for always); the
  hour starts at the first call that sees work;
- at once when a new item waits for a person (`urgent`).

"At once" means at the next call that notices it (the automatic calls look at most once per
`[scheduler].tick_min_interval_s`). ddflow has no daemon: with no timer, that
is the next `brief`, session start, `merge`, `complete` or `schedule tick`. Those start the
report; with no `[wake].sink` you read it at a brief after that one.

A due report also starts the safe recovery pass for crashed work, under the same `[recover]`
rules as at session start (`recover = false` to stop that).

## Delivery

ddflow installs no timer, cron entry or unit. Choose one of these yourself:

| you have | do |
|---|---|
| a harness with a timer or scheduled task | have it run `ddflow status-report --if-due` (or the MCP action with `if_due`) and show the text |
| cron | `*/10 * * * * cd /path/to/repo && ddflow schedule tick` |
| systemd | a user service with `ExecStart=ddflow schedule tick` and `WorkingDirectory=`, started by a timer with `OnUnitActiveSec=10min` |
| neither | nothing: a later `ddflow brief` shows it, once per agent (`in_brief`) |

A timer finds nothing to send between two reports, so it may run more often than the interval.

`schedule tick` sends the report through `[wake].sink` when one is set (cut to
`[wake].max_payload_chars`, secrets masked); otherwise, or when the sink fails, it is kept for
the next brief. The automatic calls (`brief`, `merge`, `complete`, session start) never build it
themselves, since it can take tens of seconds on a large log: they start a detached process,
and the report appears at a later brief. Nobody reads that process's stdout, so the `watch` and
`monitor` sinks are not used by it. A report nobody read is covered again by the next one; once any
agent has read it, the next one starts where it ended.
Its output is in `.ddflow/local/status-report.log`.
`[scheduler] tick = "off"` stops that automatic start.

## Your own template

```toml
# .ddflow/config.toml (the project or company), or .ddflow/local/config.toml (you)
[status_report]
sections = ["approvals", "progress", "lanes", "checklist", "cost"]
checklist = ["Is the GPU box still free?", "Anything to tell the customer?"]
interval_s = 1800
```

`sections` picks and orders; leave one out to remove it; empty means all. The ids are those of
`ddflow delta`, plus `checklist`.

| knob | default | effect |
|---|---|---|
| `enabled` | `true` | on or off |
| `interval_s` | `3600` | seconds between reports while work runs |
| `while_idle` | `false` | report with nothing running too |
| `urgent` | `true` | a new wait for a person sends at once |
| `sections` | `[]` (all) | which sections, in what order |
| `checklist` | `[]` | your own lines |
| `recover` | `true` | a due report starts the recovery pass |
| `in_brief` | `true` | show an undelivered report in `brief` |
| `brief_chars` | `2000` | cut in the brief; `0` does not cut |
| `retry_s` | `600` | wait before starting another detached pass for the same due report |

`[delta].rows` and `[delta].data_rows` bound each section here too. The checklist is never cut
except by `brief_chars` and the wake payload limit. A report cut in the brief ends with the
commands that show the cut parts again (`ddflow delta --since`, and the configured checklist).

## Ports and adapters

No new port. Time comes from the clock adapter, the detached process from the job launcher, the
outward delivery from the `[wake]` sinks, crashed work from the recovery trigger, and the state
file from `infra.fsio`. New: the due rules (`services/status_report.py`), the use case
(`api/reporting/status_report.py`), the CLI and MCP declaration and the `[status_report]` knobs.

## What it keeps

`.ddflow/local/status-report.json` (git-ignored): when the last report was made, which waits it
listed, and an undelivered report. It writes no event, except the `wake.*` record a configured
sink makes.
