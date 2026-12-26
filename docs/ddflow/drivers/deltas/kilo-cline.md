<!-- ddflow:begin drivers/deltas/kilo-cline ddflow=0.2.16 fmt=1 sha=2de36a81113a -->
# Delta: Kilo / Cline / Roo

The driver is `templates/drivers/implement-phase.md`. Read and follow it in full.

1. **Iteration is ordinary `implement` workers, one actual worker per lane.** Plan every
   Kilo lane with `ddflow spawn --plan`, passing the standard `implement` MCP prompt and its
   scope, never with a Kilo-specific orchestrator or a general monitor/controller prompt.
   Long work follows the supervised `run` or detached `process` route with background execution;
   never label a worker a BACKGROUND `task` subagent and assume the control session returns.
   Never start the worker as a FOREGROUND session goal in the operator's main chat. Never
   require Ctrl+B or any other manual detachment. Kilo records `native.blocking = yes` and
   `native.background = unknown`, so a same-harness `task` call is not a safe native route.
   The background worker holds its own session goal open and heartbeats every claim through
   every wait. `implement` performs the item work itself: `ddflow next`, claim, isolated
   worktree, every gate, merge and complete, then the next item under its continuation contract.
   Keep that prompt's continuation armed across waits exactly as its contract says; long gates
   are waits, not stops.
   For a single continuously refilling lane, keep one `implement` worker alive until its
   termination checklist permits a stop. For intentional parallelism, start independent
   ordinary `implement` workers through the same safe planner; their claims, dependencies and
   globs stay isolated and ddflow's existing scheduler/optimizer and lane cap bound the fan-out.
   Do not add a custom fan-out loop. On a runtime with no `task` subagent (Roo), follow the
   planned detached process or explicit manual fallback rather than moving long work into the
   control session, then print `ddflow next` and `ddflow cadence` as the handoff. `ddflow adopt`
   emits no dedicated command or agent.
2. **Subagents.** Use `task` for long work only if `ddflow spawn --plan` selects `native`
   after verified nonblocking facts and an effective background argument make that route safe;
   otherwise execute the returned background process route. Worktree isolation applies where supported.
3. **Asking the operator.** The `question` tool. ddflow does not read a typed answer from this
   harness. Post the request at once in a plain message with the command the operator can run in
   their own terminal, `ddflow approvals approve ID --digest DIGEST` (or `deny`; for a question
   `ddflow approvals answer ID --text ...`). A tier-3 act cannot be approved this way: the
   operator runs the refused act there themselves (`ddflow approvals show ID` names it). Say
   when it expires and what waits for it, and keep working. Wait in the background with
   `ddflow wait --approval ID`; with no background jobs, look at `ddflow approvals show ID`
   between steps, and wait in the foreground only when nothing else is left to do. While it is
   open, repeat it at the end of your turn. A turn that ends with it open leaves the way to
   resume: `ddflow pause ITEM --note 'waits for the operator' --next 'ddflow wait --approval
   ID'` (ITEM is the task that waits). Open the question tool only when nothing else is left to
   do; after its answer run `ddflow approvals attest ID`, which records it. A subagent hands the
   request to its parent, which does the same.
4. **File references.** `@path`.
5. **Commands.** Invoke the standard `implement` MCP prompt. An MCP prompt is not a
   slash-command file, so Kilo needs no command file for it. `ddflow adopt` writes no
   Kilo-specific command or orchestrator files.

MCP registration in `.kilo/kilo.json`:

```json
{ "mcp": { "ddflow": {
    "type": "local", "command": ["python3", "-P", "-m", "ddflow", "--repo", ".", "mcp"],
    "enabled": true } } }
```

The key is `mcp`, not `mcpServers`: Kilo silently ignores an `mcpServers` block. `command`
is ONE array including the arguments. `timeout`, if you add one, is in MILLISECONDS
(default 10000). Source: https://kilo.ai/docs/automate/mcp/using-in-cli

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
<!-- ddflow:end drivers/deltas/kilo-cline -->
