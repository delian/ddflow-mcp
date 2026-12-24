# Viewers: list and show for tasks, phases, bugs, research, sessions and the log

Read the project through these commands, not by opening `.ddflow/events/*.jsonl`: the log is
many shards in Lamport order and only ddflow folds it correctly. Every viewer is read-only,
prints one line per record (`show` prints the whole record) and takes `--json`.

    ddflow task list --phase P2 --state open     tasks (id, state, title, owner, date), newest change first
    ddflow phase list                            every phase with done/total task counts (unpaged)
    ddflow bug list [--all] [--sort severity]    OPEN bugs; --all adds fixed and invalid ones
    ddflow research list --state refuted         research notes; the state is the verdict
    ddflow session list [--state open|ended]     sessions; `session show <id>` reads one
    ddflow history --tail 20 [--item X]          the engineering log, one line per event
    ddflow show <id>                             one whole record: task, phase, bug, research note
    ddflow search '<text>' [--kind K] [--exact]  across records, sessions, prompts, rules, the log
    ddflow list <kind>                           the same as `<kind> list`; kind also takes lesson

One question, one command (each reads the whole log, so do not loop `show <id>`):

| Question | Command | Over MCP |
|---|---|---|
| Is X done? Which phase holds it, what else touches it? | `ddflow plan request "<the question>"` | shell only |
| What is done and left in that phase, and what waits on what? | `ddflow phase list --tasks <phase> --limit 0` | `ddflow_list kind=task phase=<phase> limit=0` |
| What state are these items in? | `ddflow show --compact <A> <B> <C>` | `ddflow_show id=<A> ids=[<B>,<C>] compact=true` |
| What needs a person? New bugs, merges, lanes? | `ddflow coordinator-report --since 24h` | `ddflow_coordinator_report since=24h` |
| What can start now? | `ddflow next --phase <phase>` | `ddflow_next phase=<phase>` |
| What was decided or learned about X? | `ddflow recall "<X>"` | `ddflow_recall query="<X>"` |
| Is this bug or task already filed? | `ddflow similar "<title>"` | `ddflow_similar text="<title>"` |
| Which titles contain a word? | `ddflow task list --match <word> --limit 0` | `ddflow_list kind=task match=<word> limit=0` |

A list is complete only when the shell prints no `PARTIAL` notice and an MCP result is not marked
`truncated`; `limit 0` gives 1000 rows at most, so page on with `offset` or narrow the filter. A
task recorded as done is a record, not proof that the feature works: look at its merge commit and
its tests before you say so.

List filters: `--state`, `--phase`, `--tag`, `--owner` (the lease holder; not `--agent`, which
is who you are), `--since` (ISO date), `--match TEXT` (id or title contains it; use it, never `| grep`, which
sees one page only), `--all` (every row up to the 1000 maximum), `--limit` (default 50; 0 is the
1000 maximum) and `--offset` (paging). A kind offers only the filters it has data for, so `bug list --tag x` is
an error, not "everything". A cut list says PARTIAL LIST, how many matched and the `--offset` of the next page, on stderr too when piped.

Exit codes: 0 = at least one row was listed, 2 = nothing matched (the message names the filters), 3 a refused value such
as an unknown `--phase`.

Over MCP these are one tool, `ddflow_list`, with `kind` = `task | phase | bug | research |
session | search` and the same filters (`id` with `kind=session` shows one session;
`match` filters id/title; `all` lifts the page; `kind=search` takes `query`, `mode`, `sources`). It returns 25 rows unless `limit` says
otherwise. The log is `ddflow_history`; one record is `ddflow_show`.
