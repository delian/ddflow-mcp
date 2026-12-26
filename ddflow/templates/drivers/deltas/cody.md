# Delta: Sourcegraph Cody

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Check availability first.** Cody Free and Pro were discontinued on 2025-07-23;
   **Cody Enterprise remains supported**. If you are not on Enterprise, this delta does
   not apply to you.
2. **Iteration.** One request runs to completion: keep going inside it — claim, run
   the gates, merge — then re-read `ddflow next`. Across requests the handoff is the
   printed `ddflow next` and `ddflow cadence` output.
3. **Subagents.** None with worktree isolation. Use a second editor window or another
   agent in a terminal; the lease keeps them apart.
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
5. **Where the rules live.** Whether Cody reads `AGENTS.md` is **not documented either
   way** in its current docs, so do not assume it does. Treat the shell surface as
   primary here: `ddflow brief`, `ddflow next`, `ddflow claim`.

## MCP registration

**No project-level file exists.** Cody is configured through the editor's own settings —
VS Code `settings.json` or JetBrains `cody_settings.json` — under a `cody.mcpServers` key
nested inside that file, not a standalone config:

```json
"cody.mcpServers": { "ddflow": { "command": "uvx", "args": ["ddflow-mcp"] } }
```

Because that is editor/user configuration rather than a repo file, it is a per-machine
step for each contributor.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
