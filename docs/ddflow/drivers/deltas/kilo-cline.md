<!-- ddflow:begin drivers/deltas/kilo-cline ddflow=0.2.13 fmt=1 sha=08e9a43671c1 -->
# Delta: Kilo / Cline / Roo

The driver is `templates/drivers/implement-phase.md`. Read and follow it in full.

1. **Iteration is ordinary `implement` workers, one actual worker per lane.** Start every
   Kilo lane as a BACKGROUND `task` subagent running the standard `implement` MCP prompt
   and its scope, never with a Kilo-specific orchestrator or a general monitor/controller
   prompt. Never start the worker as a FOREGROUND session goal in the operator's main
   chat. The background worker holds its own session goal open and heartbeats every claim
   through every wait. `implement` performs the item work itself: `ddflow next`, claim,
   isolated worktree, every gate, merge and complete, then the next item under its
   continuation contract. Keep that prompt's continuation armed across waits exactly as
   its contract says; long gates are waits, not stops.
   For a single continuously refilling lane, keep one `implement` worker alive until its
   termination checklist permits a stop. For bug-only refill, give `implement` a scope
   restricted to the current queue's bugfix work, using the existing bugfix selection and
   bugs-first queue ordering rather than a second bug queue. For intentional parallelism,
   start independent ordinary `implement` workers; their claims, dependencies and globs
   stay isolated and ddflow's existing scheduler/optimizer and lane cap bound the fan-out.
   Do not add a custom fan-out loop. On a runtime with no `task`-subagent run (Roo), the
   same `implement` invocation does ONE item directly and prints `ddflow next` and
   `ddflow cadence` as the handoff for its next invocation. The descriptor retains only
   the factual standard-lane loop and keepalive, not the dedicated dispatch or persistence
   records: `ddflow adopt` emits no dedicated command or agent.
2. **Subagents.** Use `task` only to start an ordinary `implement` worker, with worktree
   isolation where supported.
3. **Asking the operator.** The `question` tool.
4. **File references.** `@path`.
5. **Commands.** Invoke the standard `implement` MCP prompt. An MCP prompt is not a
   slash-command file, so Kilo needs no command file for it. `ddflow adopt` writes no
   Kilo-specific command or orchestrator files.

MCP registration in `.kilo/kilo.json`:

```json
{ "mcp": { "ddflow": {
    "type": "local", "command": ["python3", "-m", "ddflow", "--repo", ".", "mcp"],
    "enabled": true } } }
```

The key is `mcp`, not `mcpServers`: Kilo silently ignores an `mcpServers` block. `command`
is ONE array including the arguments. `timeout`, if you add one, is in MILLISECONDS
(default 10000). Source: https://kilo.ai/docs/automate/mcp/using-in-cli

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
<!-- ddflow:end drivers/deltas/kilo-cline -->
