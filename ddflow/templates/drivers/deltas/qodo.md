# Delta: Qodo

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Two products.** **Qodo Command** (the CLI) reads a project-root `mcp.json`, which is
   what ddflow writes. The **Qodo Gen** IDE plugin keeps per-user MCP config in the IDE,
   and organisations have an `org_mcp.json` — neither is a repo file.
2. **Iteration.** One invocation runs to completion: keep going inside it — claim,
   run the gates, merge — then re-read `ddflow next` for the next claim. Across
   invocations the handoff is the printed `ddflow next` and `ddflow cadence`.
3. **Subagents.** Qodo agents are declared in `.toml` files that list `available_tools`;
   reference the `ddflow` server there so an agent can actually call it.
4. **Asking the operator.** ddflow reads no chat answer from this harness. Post the request at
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
5. **Where the rules live.** `AGENTS.md` — Qodo detects and reads it automatically.
   `best_practices.md` at the project root additionally drives its review behaviour.

## MCP registration

Written automatically into `mcp.json` at the project root:

```json
{ "mcpServers": { "ddflow": { "command": "uvx", "args": ["ddflow-mcp"] } } }
```

**Note the unqualified filename.** If your project already uses `mcp.json` at the root
for something else, point Qodo at a different path in its agent `.toml` instead of
letting two tools fight over one name.

For **Qodo Gen** in the IDE, add the same entry through *Add new MCP* — a per-user step
no adopter can do for you.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
