# Scheduled jobs: ask, see, edit, add, remove

A scheduled job is a recurring or one-shot definition: when it fires (a time trigger or a cadence),
what it does (an action) and how it behaves when late, busy or failing. Detached one-off runs are
`ddflow job run`; the jobs here are `ddflow schedule ...` (alias `ddflow jobs`).

    ddflow schedule list | show ID | search WORDS | due [--all] [--now ISO]
    ddflow schedule preview cron "30 4 * * mon" [--tz Europe/Sofia]    the next five fire times, local and UTC
    ddflow schedule add ID --cron "30 4 * * mon" --tz UTC --action '{"kind":"note","text":"audit"}'
    ddflow schedule edit ID --set jitter=5 --title "weekly audit"
    ddflow schedule append ID triggers '{"kind":"time","at":"2030-01-01T00:00:00Z"}'
    ddflow schedule disable ID --reason WHY | enable ID | pause ID [--until 3d] | remove ID --reason WHY
    ddflow schedule run ID [--dry-run]           run ONE job now, due or not
    ddflow schedule tick                         the entry an external timer calls
    ddflow schedule watch list | check [ID] [--dry-run]    upstream-change watches (`ddflow watch` waits)

Time triggers (one form each; any may end with an IANA zone): `at` (an instant), `in` (a duration
from creation), `every` (`15m`, `3w from 2026-03-02 09:00`), `cron` (five fields; both day fields set
= either), `calendar` (`daily 09:00`, `weekly mon,thu 18:30`, `monthly 3rd fri 09:00`, `yearly 01-01`).
Every add and edit echoes the next five fire times so you can confirm the reading.

A condition gates a firing: `--set 'when={"expr":"facts.main_red == false and facts.open_bugs >= 3"}'`
(`ddflow schedule preview when "..."` shows how it reads). False: the occurrence waits; a fact that
cannot be read: it is recorded skipped and never fires. Language: docs/ddflow/job-when.md.

An agent's new job starts DISABLED: only a person enables it. A job with the same triggers, action and
scope as another is refused unless you say `--allow-duplicate`. Bindings (moment -> action) use the same
verbs under `schedule binding` and arrive with SJ-moments.

MCP: `ddflow_task action=schedule args=[VERB, words..., field=value..., @option=value...]`, e.g.
`["add","nightly","cron=30 2 * * *","tz=UTC","action={\"kind\":\"note\",\"text\":\"x\"}"]`,
`["disable","nightly","@reason=release week"]`, `["preview","cron","0 9 * * mon"]`,
`["watch","check","pypi","@dry_run=true"]`.

The MCP prompt `schedule` (`ddflow prompts get schedule`) walks an agent from plain words to a
previewed `schedule add`.

Ask your agent, in plain words:

- "What is scheduled, and what is due now?"  (it runs `ddflow schedule list` and `schedule due`)
- "Run the lessons pass every Monday at 9 Sofia time."  (it runs `ddflow schedule add ... --cron ... --tz Europe/Sofia`, shows the five fire times)
- "Pause the nightly audit until the release is out."  (it runs `ddflow schedule pause nightly --reason ...`)
- "Hold the nightly audit for three days."  (it runs `ddflow schedule pause nightly --until 3d --reason ...`; it resumes by itself)
- "Delete the one-shot reminder for Friday."  (it runs `ddflow schedule remove ID --reason ...`)
- "Did anything change upstream? Check the release watches now."  (it runs `ddflow schedule watch check`, then `schedule watch list`)
