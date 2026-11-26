# The dependency tree: `ddflow tree`

[Back to the front door](../../README.md)

`ddflow tree` (alias `deps`) is a read-only, bounded view of phases, tasks and bugs and the
`needs` between them. It writes no event, runs no git command and evaluates no gate: one pass over
the folded log, with the blocker of each item taken from the scheduler's own projection (the one
`ddflow next` and `ddflow status` use).

```sh
ddflow tree                          # the open phases: task counts and the phase needs
ddflow tree --phase P-schedule       # its tasks, a bug under its fix task
ddflow tree --item SJ-moments        # what it waits for (--up, the default), transitively
ddflow tree --item HR-probes --down  # what waits for it (reverse needs); --up --down for both
ddflow tree --critical               # the longest chain of open work (add --item for one item)
ddflow deps --item X --json          # the same, as JSON; --mermaid for a graph
```

Each row is `ID  [status] title`, indented by depth. Status is `ready`, `blocked` (with `waits for`
the open needs), `held` (ready but for the parallelism cap or the reserved slots: it waits for no
dependency, any release frees it, and a named `ddflow claim` of it is not capped), `running` (held
by whom), `review`, `done` or `phase`; a bug reads `[bug high]`. The phase headline counts `held`
apart from `blocked`, and a held row's JSON `waiting_on` is empty (the scheduler's own list of every
item in flight is for `ddflow wait`, not a dependency).
A sub-tree shared by two parents is printed once and marked `(see above)`, a cycle is marked
`(cycle)` once and not followed, a need that is not in the queue is `(missing)`, and the row at the
depth cut says how many more lie below it. Filters: `--state open|ready|blocked|held|running|review|done`
(a comma list), `--tag T`, `--wave N`, `--no-bugs`.

## Bounds and speed

`--depth N` (default `[tree].depth` = 3) bounds the walk and `--max-rows N` (default
`[tree].max_rows`, else `[output].max_rows`) the output: the last line counts the rest and names
the flag that narrows the view (`--phase`, `--item`, `--state`, `--depth`) or raises `--max-rows`.
On a queue of about 5800 tasks and 1900 bugs the scheduler projection plus the tree take about
half a second on a loaded host and the tree alone a few tens of milliseconds
(`tests/test_depstree_perf.py` holds both budgets); what a first command in a fresh process also
pays is the fold of the log, which every command pays.

## Over MCP

`tree` is an action of `ddflow_view` (`action=tree`, also callable as `ddflow_tree`), with `item`,
`phase`, `state`, `tag` and `depth`, and `view=up|down|critical|mermaid`. The result carries the
rows (`id`, `kind`, `title`, `state`, `status`, `depth`, `waiting_on`, `mark`, `note`), `truncated`
and the narrowing `hint`, plus the rendered `text`. It cost about 170 session-start tokens; the
operator raised the ceiling for it (33600 to 33800, 2026-11-24).

Prompt examples: "show me the dependency tree of P-schedule" is `ddflow tree --phase P-schedule`;
"what blocks SJ-moments" is `ddflow tree --item SJ-moments --up`; "what waits for HR-probes" is
`ddflow tree --item HR-probes --down`; "show 5 levels, at most 100 rows" is `ddflow config tree.depth 5`
and `ddflow config tree.max_rows 100`.
