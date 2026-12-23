# What changed since a time: `ddflow delta`

One read-only call for what a control session would otherwise collect with several commands.

```
ddflow delta                              # the [delta].since window (24h)
ddflow delta --since 90m
ddflow delta --since 2026-12-14T09:00Z --sections bugs,lanes --full
```

Over MCP it is `ddflow_view action=delta` (tool `ddflow_delta`), with `since`, `sections` and
`full`. Every harness gets the same answer; it needs no network.

`--since` is a duration back from now (`90m`, `24h`, `7d`) or a date or time; a time without a
zone is read as UTC. It writes no event and does not move the `ddflow changes` cursor.

Like `status` and `digest` it answers from the checkout the ddflow server runs on, where the
event log lives, so there is no local step to hand back to the caller. A source that cannot be
read there is `unavailable` with its reason.

## Sections

In the default order. "Now" sections describe the present and ignore `since`.

| id | what | window |
|---|---|---|
| `approvals` | approval requests and questions waiting for a person | now |
| `digest` | the operator queue (`ddflow digest`): how many wait, which ids | now |
| `main` | main green, red or unknown (`ddflow main`, without asking the remote) | now |
| `lanes` | live, stale and stopped-unfinished lanes | now |
| `recovery` | recoverable work, classed as `ddflow recover --all --plan` classes it | now |
| `jobs` | due scheduled jobs; failed runs since; dead jobs not yet recorded as ended | both |
| `progress` | items completed, merged and claimed, gate outcomes; open and ready counts | since |
| `bugs` | new bugs by severity (worst first), fixed, still open | since |
| `changes` | rules, decisions, lessons and research that changed, binding first | since |
| `cost` | dollars recorded on events (`cost_usd`) | since |

## The data

`--json` (and the MCP body) carries `since`, `now`, `needs_person` (the ids of sections with
something waiting on a person), `text`, and `sections`. Each section is
`{id, title, status, reason, needs_person, data, lines}`, so a template can select and order
them by `id`. `lines` is the text form, its first line the headline.

To keep the answer small, each list in `data` is cut at `[delta].data_rows` with the rest
counted in `<key>_more`, and `lines` is cut at `[delta].rows` detail lines. Each list is in
order of importance (worst bugs, rows a person must act on). `--full` lifts both cuts, unless
`[output].allow_full` is false.

`status` is `ok` or `unavailable`. A source that cannot be read, an unknown section name, or a
cost nobody measured is `unavailable` with the `reason`, never an empty list or a zero. When
some lane runs carry no cost, the total is reported as a floor with the number unmeasured.

## Settings (`[delta]`)

| knob | default | effect |
|---|---|---|
| `since` | `"24h"` | the window used when `--since` is absent |
| `sections` | `""` (all) | which sections, in what order, comma separated |
| `rows` | `5` | detail lines per section in the text before `+N more`; `0` prints headlines only |
| `data_rows` | `10` | rows of each list in `data` before `<key>_more`; `0` lifts the cut |

## Cost of a call

It folds the log once and reads the events once for all sections. The `recovery` section looks
at worktrees with the same bound as the other read-only views
(`[lease].scan_view_trees_max`), so a tree past the bound reads as unmeasured. On a large log
and many worktrees the fold and the lane ledger dominate and the call takes tens of seconds.

The exit code is 2 (could not run) when every requested section is unavailable, and 0
when at least one answered.

## The queue as it stands: `ddflow metrics queue`

`delta` says what changed; `ddflow metrics queue` (MCP: `ddflow_view action=metrics
view=queue`, or `ddflow_metrics view=queue`) says where the queue is, so a controller needs no
script and no run of several commands:

- tasks by state (the buckets `status` counts) and bugs by state;
- open bugs by severity, and those no open task was filed to fix;
- open, done and abandoned tasks per phase (most open first), the phases nearest to closing and
  the ones closed;
- open tasks by priority, and open, done and abandoned per wave (`wave:3` and `wave3` are one);
- the longest open dependency chain;
- what changed since `--since` (default `[delta].coordinator_since`).

`--phase P` narrows every figure, the changes too, to one phase. The text shows `[delta].rows`
lines of each list; `--json` carries `[delta].data_rows` rows of it, the rest counted in
`<key>_more`. The two limits are independent. `--full` shows
everything where `[output].allow_full` lets it. It is read-only.
