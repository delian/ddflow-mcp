# The dependency tree

`ddflow tree` (alias `deps`) shows phases, tasks and bugs and what waits for what, read only and
bounded.

    ddflow tree                          the open phases with their task counts
    ddflow tree --phase P                its tasks; a bug hangs under its fix task
    ddflow tree --item ID [--up|--down]  what it waits for (default) / what waits for it
    ddflow tree --critical [--item ID]   the longest chain of open work
    ddflow tree ... --json | --mermaid   machine or graph form

Bounds: `--depth N`, `--max-rows N`, `--state`, `--tag`, `--wave N`, `--no-bugs`; the last line
names the flag that narrows an over-long answer. Prompt examples: "show me the dependency tree of
P-schedule", "what blocks SJ-moments", "what waits for HR-probes". A page: docs/guide/tree.md.
