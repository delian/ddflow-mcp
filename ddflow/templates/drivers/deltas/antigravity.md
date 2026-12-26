# Delta: Google Antigravity

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** Antigravity is agent-first and can run multi-step work: keep going inside
   its run — claim a task, run its gates to the merge, re-read `ddflow next` for the next
   claim — until nothing is ready; an open ask holds up only its own item (see 3). Print
   `ddflow next` and `ddflow cadence` at the end of each unit; that print is the handoff.
2. **Subagents.** Where the IDE runs several agents, each must claim its own item — the
   lease is what keeps two of them off one file.
3. **Asking the operator.** ddflow reads no chat answer from this harness. Post the request at
   once in a plain message with the command the operator runs in their own terminal,
   `ddflow approvals approve ID --digest DIGEST` (or `deny`; for a question
   `ddflow approvals answer ID --text ...`). A tier-3 act cannot be approved this way: the
   operator runs the refused act there themselves (`ddflow approvals show ID` names it). Say
   when it expires and what waits for it, and keep working. Wait in the background with
   `ddflow wait --approval ID`; with no background jobs, look at `ddflow approvals show ID`
   between steps, and wait in the foreground only when nothing else is left to do. While it is
   open, repeat it at the end of your turn. A turn that ends with it open leaves the way to
   resume: `ddflow pause ITEM --note 'waits for the operator' --next 'ddflow wait --approval
   ID'` (ITEM is the task that waits).
4. **File references.** Plain repository-relative paths.
5. **Where the rules live.** `AGENTS.md` or `GEMINI.md` at the repo root, or
   `.agents/rules/` for workspace rules. ddflow writes `AGENTS.md`.

## MCP registration

Written automatically into `.agents/mcp_config.json`, the workspace-local config
(the global one is `~/.gemini/config/mcp_config.json`):

```json
{ "mcpServers": { "ddflow": { "command": "uvx", "args": ["ddflow-mcp"] } } }
```

Documented per-server keys are `command`, `args`, `env` and `cwd`. Remote transports need
`serverUrl` — the legacy `url` / `httpUrl` keys are not supported.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
