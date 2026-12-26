# Delta: Tabnine

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** One request runs to completion: keep going inside it — claim, run
   the gates, merge — then re-read `ddflow next` for the next claim. Across requests
   the handoff is the printed `ddflow next` and `ddflow cadence`.
2. **Subagents.** None with worktree isolation. Use a second editor window or another
   agent in a terminal; ddflow's leases coordinate processes.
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
5. **Where the rules live.** Tabnine's own convention is
   `.tabnine/guidelines/*.md`, **not** `AGENTS.md`. `ddflow adopt` writes
   **`.tabnine/guidelines/ddflow.md`** with the managed block in it, so Tabnine reads the
   rules from the surface it actually consults. `ddflow doctor` reports drift between that
   copy and `AGENTS.md`. Your other guideline files are untouched.

## MCP registration

Written automatically into `.tabnine/agent/settings.json`, the **project** scope:

```json
{ "mcpServers": { "ddflow": { "command": "uvx", "args": ["ddflow-mcp"] } } }
```

The three scopes — project, user (`~/.tabnine/agent/settings.json`) and system — are
**shallow-merged**, not overridden, so a `mcpServers` map defined at a higher scope is
replaced wholesale by this one rather than merged key-by-key. If you rely on user-level
servers as well, declare them here too.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.

## Bespoke hook dialect

Tabnine is the one agent left on the `gemini` hook style (`json_context` emitter, `BeforeAgent`/`BeforeTool` events, timeouts in milliseconds): the Gemini CLI it was forked from is retired (D-retire-gemini-cli), so this dialect has a single user and is a recorded parity gap. Its read tools (`read_file`, `read_many_files`, `search_file_content`, `list_directory`) are the Gemini CLI's names, declared from that fork lineage and not re-verified against Tabnine.
