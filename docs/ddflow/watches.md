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

## Not done yet

The `ddflow` verbs to list and check watches and the MCP action are tracked as P-schedule.watch-surfaces
(`ddflow watch` already exists: it waits for a job, a file, a pid or a gate), and a doctor note for a watch
silent for N reads (`State.watch_state[...].failures` carries the count).
