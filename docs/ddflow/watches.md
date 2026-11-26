# Watches: noticing a change upstream (P-schedule.watch)

A watch reads ONE value from a source, compares it with the last value it saw, and on a change files a
**proposal item** with the evidence. It never installs, upgrades or runs anything on its own. It is what the
companion lifecycle (D-companion-lifecycle-answers-2026-11-24) uses to notice a new companion version, and
what a project uses to notice a new release, changelog entry or command output.

## Definition: `.ddflow/watches/<id>.toml`

```toml
read       = "json:info.version"   # text | line:N | json:a.b.0   (closed set: no regex, no code)
compare    = "newer"               # changed (default) | newer (a version that went up)
interval_s = 86400                 # never under [watch].min_interval_s
proposal   = "upgrade"             # upgrade | research: what the filed item is
phase      = "P-upgrades"          # optional parent of the item
tags       = ["companion"]

[source]                           # one of
kind = "http"                      # url = "https://pypi.org/pypi/ddflow-mcp/json"
url  = "https://pypi.org/pypi/ddflow-mcp/json"
# kind = "command"  argv = ["git", "ls-remote", "--tags", "origin"]
# kind = "file"     path = "VERSION"        (inside the project)
```

A misspelt field is refused (`watch.build`), and a broken file is reported and left out.

## What a read does

| Result | Meaning |
|---|---|
| `baseline` | the first read: the value is recorded, nothing is filed |
| `unchanged` | same as the last value (or, under `newer`, not a higher version) |
| `changed` | a proposal item `watch-<id>-<digest8>` is filed through the one add path (duplicate check), carrying old value, new value, source and time; one item per new value, however often it is seen |
| `unavailable` | the source could not be read (host or program not allowed, timeout, error, empty or non-JSON text, a value that is not a version under `newer`): recorded and counted, **never 'unchanged'** |

What was seen is `watch.observed` in the log (it replays and merges; `State.watch_state`). The read throttle is
local (`.ddflow/local/watch.json`): a watch is read at most every `max(interval_s, [watch].min_interval_s)`,
and a clock set back never reads twice.

## Bounds and consent

`[watch]` knobs: `timeout_s`, `max_bytes`, `max_value_chars`, `max_per_tick` (reads per tick), `min_interval_s`.
Nothing leaves the machine for a committed definition the operator did not approve: `allowed_hosts` (http) and
`allowed_commands` (command, run as an argv, never a shell) are **operator-only** knobs and empty by default, so
every http and command watch is `unavailable` until the operator allows its host or program.

## Where it runs, and the ports

The schedule tick's `watch` stage (`schedule_tick.STAGES`; no daemon): lazily at brief, session start, merge
and complete, or `ddflow schedule tick`. Sources are `services/watches/readers.py` behind injectable ports
(`HttpClient` with `FakeHttpClient`, an argv runner, a file reader); the rules are pure `core/watch.py`. A new
source kind is a new reader registration.

## See and check them

    ddflow schedule watch list                    every watch: source, last value, failures in a row, next read
    ddflow schedule watch check [ID] [--dry-run]  read one (or every enabled) watch NOW, whatever its throttle

They live under `ddflow schedule`, beside `schedule trigger`, because a watch is a stage of the schedule tick;
`ddflow watch` already names the wait command (a job, a file, a pid or a gate) and keeps it. `check` is bounded
by `[watch].max_per_tick` (the report says `stopped` when it read fewer) and marks the throttle as a tick does;
`--dry-run` says what it would read and writes nothing. MCP: the existing schedule action,
`ddflow_task action=schedule args=["watch","check","pypi","@dry_run=true"]`; no new tool or action.

## A silent watch

After `[watch].silent_after_reads` (default 3; 0 never) reads in a row that could not be made, `ddflow doctor`
notes `watch-silent` for the watch: owner `operator`, next call `ddflow schedule watch check <id>`, and the dedupe
key `schedule:watch-silent:<id>:<when its value was last recorded>` (a baseline, a change or the recovery that
ends a streak; an unchanged read writes nothing) -- the same for one silence however long it lasts, a new one after
the watch has read again. The schedule alert stage delivers it once to an agent subscribed to `schedule_alert`.
