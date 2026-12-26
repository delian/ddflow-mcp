<!-- ddflow:begin drivers/deltas/vscode ddflow=0.2.16 fmt=1 sha=01df2a9fd671 -->
# Delta: VS Code (any agent)

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Scope.** This covers VS Code's OWN MCP support, which every VS Code agent shares —
   Copilot Chat, and any extension that speaks MCP. GitHub Copilot also has surfaces
   outside VS Code (a CLI, a cloud coding agent); those are `github-copilot.md`. Adopt
   **both** if you use Copilot inside VS Code and on the command line.
2. **Iteration runs in the background; the operator is the exception, not the driver.**
   Orchestrate from a BACKGROUND surface — a second window or a terminal agent — so the
   operator's chat is never blocked by a foreground loop: one read of
   `ddflow next --json`, fan each ready item to one window/terminal agent each (the
   dispatched process claims its OWN item — ddflow's exclusive lease refuses a duplicate)
   mapping `tier:fast|balanced|deep` to model choice, and a re-read of `next` after each
   merge or park. Keep the wave alive until each dispatched window/terminal has exited
   (merged or parked) and `ddflow next` reports no ready and no held/blocked; stop only on
   that empty scope or when
   everything left waits for the operator (see 4). Within one request run the gates — merge or
   park — re-reading `next` after each until the scope is empty; end the request with
   `ddflow_next` and `ddflow_cadence` output only as the handoff to the next invocation.
   Nothing persists between requests, so printing the handoff IS the restart point, and the
   wave position is the committed event log. These loop facts are the `[orchestration]`
   record in `ddflow/harnesses/vscode.toml`.
3. **Subagents.** None with worktree isolation. For parallelism open a second window on
   the same repo, or run another agent in a terminal; ddflow's leases coordinate
   *processes*, so each claims its own item and gets its own worktree.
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
5. **Where the rules live.** `AGENTS.md`. VS Code has no rules format of its own.

## MCP registration

Written automatically into `.vscode/mcp.json`. Note the top-level key is **`servers`**,
not `mcpServers`, and the transport is named:

```json
{ "servers": { "ddflow": { "type": "stdio", "command": "uvx", "args": ["ddflow-mcp"] } } }
```

VS Code also accepts a root `.mcp.json` using `mcpServers` as a portable format shared
with Claude Code and Cursor. ddflow writes the native `.vscode/mcp.json`; if you would
rather have the portable one, adopt `claude` as well — it writes exactly that file.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
<!-- ddflow:end drivers/deltas/vscode -->
