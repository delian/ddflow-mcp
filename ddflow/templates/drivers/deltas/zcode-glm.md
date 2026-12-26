# Delta: ZCode (GLM / Zhipu)

> **SUSPENDED while `glm` is in `[harness].suspended` (the default; operator, 2026-11-14).**
> ZCode support is paused until the agent's code is of good quality: `ddflow adopt`, `setup`
> and `onboard` do not offer or write it, and nothing below is installed or updated for it.
> This note is kept so support can be restored with `ddflow harness resume glm`; once
> resumed, the instructions below apply again and this banner no longer does.

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** One request runs to completion of one task. Across requests the
   handoff is the printed `ddflow next` and `ddflow cadence` — nothing persists, print
   both at the end of every turn. Within the request, keep going through claim, the
   gates and the merge; the request ends when the merge lands or only an open ask is left (see 3).
2. **Subagents.** Where supported, one claimed item each.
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
5. **Where the rules live.** `AGENTS.md`. ZCode's own instruction-file convention is not
   documented publicly at the time of writing, so `AGENTS.md` is what ddflow writes.

## MCP registration

Written automatically into `.zcode/config.json`. Servers nest under **`mcp` → `servers`**,
which is ZCode's native shape:

```json
{ "mcp": { "servers": { "ddflow": { "command": "uvx", "args": ["ddflow-mcp"] } } } }
```

ZCode also accepts the industry-standard `.agents/mcp.json` with a top-level
`mcpServers`. The native file is the one that binds, so that is the one written.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
