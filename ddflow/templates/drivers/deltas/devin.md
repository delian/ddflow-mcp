# Delta: Devin (CLI and cloud)

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Two products, one of which no repo file can configure.** The **Devin CLI** reads
   `.devin/mcp_config.json` from the project, and that is what ddflow writes. **Cloud
   Devin sessions** are configured in the web UI / org settings instead.
2. **Iteration.** Cloud sessions run long and autonomously: keep going inside one —
   claim an item, run its gates to the merge, re-read `ddflow next`, repeat — until nothing is
   ready; an open ask holds up only its own item (see 4); one claimed item at a time. The CLI runs per
   invocation, and `ddflow next` printed at the end is its handoff.
3. **Subagents.** A cloud session already works in its own checkout, so set
   `worktree.enabled = false` for those runs — the isolation is already there, and a
   worktree inside an ephemeral clone is a directory the merge step cannot reach.
4. **Asking the operator.** In the cloud, post the request in the session UI, with the id,
   digest, expiry and what waits for it, and keep working. In the CLI no chat answer is read
   from this harness. Post the request at once in a plain message with the command the operator
   runs in their own terminal, `ddflow approvals approve ID --digest DIGEST` (or `deny`; for a
   question `ddflow approvals answer ID --text ...`). A tier-3 act cannot be approved this way:
   the operator runs the refused act there themselves (`ddflow approvals show ID` names it). Say
   when it expires and what waits for it, and keep working. Wait in the background with
   `ddflow wait --approval ID`; with no background jobs, look at `ddflow approvals show ID`
   between steps, and wait in the foreground only when nothing else is left to do. While it is
   open, repeat it at the end of your turn. A turn that ends with it open leaves the way to
   resume: `ddflow pause ITEM --note 'waits for the operator' --next 'ddflow wait --approval
   ID'` (ITEM is the task that waits).
5. **Where the rules live.** `AGENTS.md` at the repo root, read automatically.

## MCP registration

Written automatically into `.devin/mcp_config.json` — the git-tracked **project** scope:

```json
{ "mcpServers": { "ddflow": { "command": "uvx", "args": ["ddflow-mcp"] } } }
```

A `.devin/mcp_config.local.json` sibling exists for secrets and is gitignored; ddflow
writes neither secrets nor that file. **Whether this project file also applies to cloud
Devin sessions is not documented** — the docs describe it under the CLI — so treat the
cloud side as the manual step and add the server in its settings too.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
