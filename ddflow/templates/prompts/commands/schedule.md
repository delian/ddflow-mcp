Turn the operator's plain words into a scheduled job with `ddflow schedule`, show them when it will fire,
and save it only once they agree.{% if scope %} What they asked for: {{ scope }}.{% endif %}

ddflow does NOT read natural language. You translate the words into ONE spec of the closed time grammar,
check it with `ddflow schedule preview`, and only then add the job. Never invent a field: a job has the
fields `ddflow schedule add --help` lists (or `--set field=value` for the rest of the schema); anything else
is refused, and a guess that slips through does the wrong thing at 3 a.m.

## 1. Pick the one time form

| The operator says | Form | Spec |
| --- | --- | --- |
| once, at a moment ("on 4 January at 9") | `at` | `2027-01-04T09:00 Europe/Sofia` (an instant; a zone is required unless it ends in Z) |
| once, after a while ("in 5 minutes") | `in` | `5m`, `2h30m`, `1d` |
| every N units ("every 3rd week", "every 2 hours") | `every` | `3w from 2026-03-02 09:00`, `2h` |
| on a calendar ("every weekday at 18:30", "every 1st of January at 9") | `calendar` | `weekly mon,tue,wed,thu,fri 18:30` (weekdays are listed, no ranges), `monthly 3rd fri 09:00`, `monthly 1 09:00`, `yearly 01-01 09:00` |
| a cron line they already have | `cron` | `30 4 * * mon` (five fields; both day fields set means either) |

**Ask when the words do not settle what the form needs; never pick one silently:** for `at`, the date (with
its year) and the time; for `every`, where the cycle starts; for `calendar` and `cron`, which days (every
day, which weekdays, which day of the month or year) and the time of day; and for each of `at`, `every`,
`calendar` and `cron`, the zone. A relative `in` ("in 5 minutes") needs none of these: do not ask, add it. The
examples below name what applies in the operator's words, as they will after you ask.
A job's `--tz` is an IANA zone (`Europe/Sofia`, `UTC`), never an offset; without it the machine's zone is used.

## 2. Preview before saving

Show the operator the next five fire times, local and UTC, and let them confirm the reading:

- `ddflow schedule preview calendar "yearly 01-01 09:00" --tz Europe/Sofia`
- `ddflow schedule preview every "3w from 2026-03-02 09:00" --tz UTC`

MCP: the schedule action of `ddflow_task`, e.g. `["preview","cron","30 4 * * mon"]`.

## 3. Add it

Plain words (once the operator has settled what the form needs), and the call you make for each:

- "in 5 minutes, remind me to check the deploy": `ddflow schedule add check-deploy --in 5m --action '{"kind":"note","text":"check the deploy"}'`
- "every 3rd week, from Monday 4 January 2027 at 9 UTC, run the dependency audit": `ddflow schedule add dep-audit --every "3w from 2027-01-04 09:00" --tz UTC --action '{"kind":"note","text":"run the dependency audit"}'`
- "every 1st of January at 9, Sofia time, review the licences": `ddflow schedule add licence-review --calendar "yearly 01-01 09:00" --tz Europe/Sofia --action '{"kind":"note","text":"review the licences"}'`
- "every Monday at 04:30 UTC, run the lessons pass": `ddflow schedule add lessons-weekly --cron "30 4 * * mon" --tz UTC --action '{"kind":"note","text":"run the lessons pass"}'`
- "every weekday at 18:30 UTC, triage new bugs": `ddflow schedule add bug-triage --calendar "weekly mon,tue,wed,thu,fri 18:30" --tz UTC --action '{"kind":"note","text":"triage new bugs"}'`

MCP (the same action, `field=value` words; put the zone at the END OF THE SPEC, since a separate `tz=` word is
not saved on add yet, B5380d7a672): `["add","nightly","cron=30 2 * * * UTC","action={\"kind\":\"note\",\"text\":\"nightly audit\"}"]`,
`["add","quarterly","calendar=monthly 3rd fri 09:00 UTC","action={\"kind\":\"note\",\"text\":\"quarterly review\"}"]`.

Every add echoes the next five fire times: read them back to the operator.

**A job you add as an agent starts DISABLED.** It is a proposal: a person enables it from their own terminal
with `ddflow schedule enable ID`. You cannot enable it and must not try another route; tell the operator the
exact command. A job the same as an existing one (same triggers, action and scope) is refused: edit that one.

**A near one-shot cannot wait for that.** "In 5 minutes" added by you will not fire in 5 minutes unless a
person enables it first; enabled late, a missed one-shot runs once at once. Say so before adding it, and
offer the operator the exact add line to run themselves (their job starts enabled), or
the `enable` line to run at once. Never read back "it fires at 09:05" for a job that waits for a person.

## 4. See, change, pause, remove

- what is scheduled and what is due: `ddflow schedule list`, `ddflow schedule show ID`, `ddflow schedule due --all`
- change a field: `ddflow schedule edit ID --title "weekly audit"` (or `--set field=value`); add one trigger with
  `ddflow schedule append ID triggers '{"kind":"time","at":"2030-01-01T00:00:00Z"}'`
- hold it for a while: `ddflow schedule pause ID --until 3d --reason WHY` (it resumes by itself); off until
  someone turns it back on: `ddflow schedule disable ID --reason WHY`
- delete it (kept in the log, with the reason): `ddflow schedule remove ID --reason WHY`

The full reference is `ddflow help schedule`; the condition a job may carry (`when`) is in
`docs/ddflow/job-when.md`. End by telling the operator what was saved, whether it waits for a person to
enable it, and its next fire time.
