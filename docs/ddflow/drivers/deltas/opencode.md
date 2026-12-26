<!-- ddflow:begin drivers/deltas/opencode ddflow=0.2.16 fmt=1 sha=277609db7041 -->
# Delta: opencode

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration leaves the control session free; the operator is the exception, not the driver.**
   Read `ddflow next --json`, claim each ready item, then use `ddflow spawn --plan` for every
   worker and follow the route it returns. Long work uses the supervised `run` route or the
   detached `process` route with `agent_action.background = true`; `native` is selectable only
   for a known nonblocking call carrying an effective background argument. After each merge or
   park, re-read `next` for the next wave. Never require Ctrl+B or any other manual detachment.
   The official V2 agents documentation says subagents always run in the background, but the
   operator observed opencode 2.3.0 putting every task in the foreground until Ctrl+B, matching
   the earlier 1.19.0 observation. Keep that documented contract as a lead, not as permission for
   a `task`/`subtask` lane: only a plan whose selected route is `native` may emit one. Nothing
   persists between requests, so across requests the handoff is the printed `ddflow next` +
   `ddflow cadence` at the turn's end; the wave position is ddflow's own committed event
   log. Stop only when everything left needs an operator answer (see 3) or the scope is empty.
2. **Subagents.** Follow the planner, not the subagent feature's label: an opencode
   `task`/`subtask` loop is not presumed nonblocking, and the generic long-work route remains a
   detached supervised/headless process while its blocking facts are `yes` or uncertain.
3. **Asking the operator.** ddflow does not read a typed answer or a question tool answer from
   this harness. Post the request at once in a plain message with the command the operator runs
   in their own terminal, `ddflow approvals approve ID --digest DIGEST` (or `deny`; for a
   question `ddflow approvals answer ID --text ...`). A tier-3 act cannot be approved this way:
   the operator runs the refused act there themselves (`ddflow approvals show ID` names it). Say
   when it expires and what waits for it, and keep working. Wait in the background with
   `ddflow wait --approval ID`; with no background jobs, look at `ddflow approvals show ID`
   between steps, and wait in the foreground only when nothing else is left to do. While it is
   open, repeat it at the end of your turn. A turn that ends with it open leaves the way to
   resume: `ddflow pause ITEM --note 'waits for the operator' --next 'ddflow wait --approval
   ID'` (ITEM is the task that waits). A subagent hands the request to its parent, which does
   the same.
4. **File references.** Plain repository-relative paths.
5. **Where the rules live.** `AGENTS.md`.

## MCP registration

Written automatically into `opencode.json` at the project root. **opencode's shape is its
own** — `command` is ONE array that includes the arguments, the transport is named, and
`enabled` is explicit:

```json
{ "mcp": { "ddflow": {
    "type": "local", "command": ["uvx", "ddflow-mcp"], "enabled": true } } }
```

Handing opencode the `{"command": "uvx", "args": [...]}` form used by most other agents
produces valid JSON that starts nothing, which is why this file is generated rather than
copied from another agent's.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
<!-- ddflow:end drivers/deltas/opencode -->
