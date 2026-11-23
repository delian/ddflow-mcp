# Scheduled job fields (SJ-fields)

A scheduled job (`schedule.defined` / `schedule.updated` events, `.ddflow/schedules/<id>.toml`, or the
`[cadence]` mapping) carries the fields below. The pure validation lives in `core/schedule_fields.py`
(no I/O, no clock, no zone database: the zone check is injected by `services/schedule_fields.py`), so
the log writer and the TOML loader give the same answer. A definition written before these fields
folds unchanged: every new field has a default. An unknown field is refused (a misspelt `scope_glob`
must not silently widen a job), and every collection and text is bounded.

Decisions: D-schedule-semantics-2026-11-23 (the operator's semantics), D-sched-no-daemon-r2,
D-trigger-actions-create-items. Research: `.ddflow/local/research-scheduler/`.

## What fires it and what it does

| Field | Meaning | Validation |
|---|---|---|
| `cadence` | the legacy count or elapsed-days cadence | `every_days`, `every_tasks` or `every_phases` (services/schedule) |
| `triggers` | a list of `time`, `event` and `threshold` entries sharing one action and policy | at most 16; `time`: exactly one of `at`, `in`, `every`, `cron`, `calendar` (the grammar of the text is SJ-time-spec's; shape and length are bound here); `event`: `event` (a kind or moment), optional `match` (up to 8 name = scalar pairs), `debounce_s`, `cooldown_s`; `threshold`: `metric`, `op` in `< <= == >= >`, finite `value` |
| `when` | a predicate over named facts: `all` / `any` / `not` of nodes, or a `{fact, op, value}` leaf (`in` takes a list) | data, never evaluated here (SJ-when); at most 4 deep and 32 nodes |
| `action` | what a firing does: `file_item`, `check`, `command`, `prompt`, `notify`, `bug` or `note` | per kind, unknown keys refused; `command` and `check` take an `argv` LIST (a shell line is refused), `command` is read-only unless `mutating = true` (a person's act); `prompt` takes `template` and `delivery` (`file_item` default, `steer`, `lane`); `notify` needs `text` and `next_call` and the job an `owner` (r-alert-owner-next-call) |

A job needs a `cadence` or at least one trigger, and may have both.

## When it fires (calendar semantics)

| Field | Default | Meaning |
|---|---|---|
| `tz` | "" (the project's, then the machine's zone) | an IANA zone name, never only an offset; shape checked in the core, existence by the service against the host's tz database |
| `on_gap` | `shift` | a time inside a spring-forward gap runs at the next valid time; `skip` drops that day |
| `on_fold` | `first` | a time repeated by a fall-back runs once, at its first occurrence; `last` the second |
| `misfire` | by what the job does | `skip`, `run_once` or `coalesce`; "" = a one-shot (`at` or `in` only) runs once when late, a `command` or `check` coalesces to one run, a prompt and everything else skips (`effective_misfire`) |
| `grace_s` | 0 = 1 hour (15 minutes for a one-shot) | how late a run may still start (`effective_grace_s`) |
| `overlap` | `skip` | a run due while the previous one is open: `skip`, `queue_one`, `replace` or `allow` |
| `jitter` | 0 | minutes a due run may be spread by |
| `retry` | none | `{max}`, 0 to 10 |
| `timeout_s` | 0 = the action kind's default | at most one day |
| `expires_at` | "" | a UTC instant (`2027-01-01T00:00:00Z`); any other offset is refused |
| `max_runs` | 0 = no cap | a cap on runs |
| `limits` | none | `max_runs_per_window` (needs `window_s`), `window_s`, `backoff_base_s`, `backoff_max_s` (not below the base), `budget_tokens`, `budget_usd` (SJ-limits enforces them) |
| `owner` | "" | the person or agent id that answers for the job |

## What no author can set

`layer`, `locked`, `origin` and `definition_hash` are DERIVED: `layer` from where the definition lives
(`layer_of_source`: a recorded job and a project file are `project`, `[cadence]` is `default`, a file under
a policy directory is `company`, under the user's config directory `user`, under `.ddflow/local` `local`),
`origin` and `definition_hash` by the trust step (SJ-trust-authoring), `locked` by a company policy
file. They are not in the event schema, the fold never copies them from an event, and naming one in a
definition is refused with "derived from where a definition lives".

An agent cannot enable a job (its definitions start disabled; a person enables them) and cannot define
a mutating command (SJ-job-security). `services.schedule.build(id, spec, author="agent")` applies both.

## The event kinds

No new kind: the fields ride `schedule.defined` (a whole definition; an omitted field takes its
default) and `schedule.updated` (only the fields carried change). `schedule.defined` declares them in
`templates/events/jobs.toml`; `action` is a redacted text field, so a secret placed in an argv or a
message is removed from the committed log. The fold deep-copies nested tables, so a folded job shares
nothing with its event.

Not here: the time grammar and `next_occurrence` (SJ-time-spec), the `when` evaluator (SJ-when,
SJ-when-grammar), running an action (SJ-actions, B-sched-run), enforcing limits (SJ-limits), trust and
authoring surfaces (SJ-trust-authoring, B-sched-author), company layering (SJ-company-jobs).
