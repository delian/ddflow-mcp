# Delta: Cline

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** Cline's `task` tool is the fan-out: hand one claimed item to each task.
   Run tasks until the phase empties, re-reading `ddflow next` after each merge — but
   nothing persists between requests, so across requests print `ddflow next` and
   `ddflow cadence` as the handoff. The one-request loop is the operator's; the
   within-request loop is yours.
2. **Subagents.** Cline's `task` tool, one claimed item each.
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
4. **File references.** `@path`.
5. **Where the rules live.** `.clinerules/` — a directory of Markdown files at the repo
   root, version-controlled. `ddflow adopt` writes **`.clinerules/ddflow.md`** with the
   managed block in it, alongside `AGENTS.md`, and `ddflow doctor` reports either one
   drifting. Your own files in `.clinerules/` are untouched. Cline also reads a global
   `~/.agents/AGENTS.md`.

## MCP registration

**No project-level MCP file exists.** Cline keeps MCP servers in a single GLOBAL settings
file outside the repository, so this is a per-machine step ddflow cannot do for you. Add:

```json
{ "mcpServers": { "ddflow": { "command": "uvx", "args": ["ddflow-mcp"] } } }
```

via Cline's MCP Servers panel (*Configure MCP Servers*), which is the reliable route —
the documented path for the file itself has been reported as disagreeing with what the
code reads, so prefer the UI over hand-editing.

The `kilo` target covers Kilo Code and Roo, which share Cline's lineage but do have a
project file.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
