# Delta: Kimi Code CLI

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** One request runs to completion of its task. Across invocations run
   ONE task, then print `ddflow next` and
   `ddflow cadence` — that output is the handoff to the next invocation.
2. **Subagents.** Kimi Code has sub-agents; give each its own claimed item, never two
   tasks to one session expecting isolation.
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
5. **Where the rules live.** `AGENTS.md`.

## MCP registration

Written automatically into `.kimi-code/mcp.json`, the PROJECT-level file, which takes
precedence over the user-level `~/.kimi-code/mcp-config`:

```json
{ "mcpServers": { "ddflow": { "command": "uvx", "args": ["ddflow-mcp"] } } }
```

An entry with a `command` field is a stdio server. Note this is **not** a repo-root
`.mcp.json`: several third-party write-ups say Kimi reuses Claude Code's file, and the
official documentation says the config is `.kimi-code/mcp.json`. Kimi also offers
`/mcp-config` to add servers conversationally, which edits the same file.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
