# Delta: Goose

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** Within one session keep going: claim a task, run its gates, merge, then
   read `ddflow next` again for the next task — the session ends when nothing is ready; an
   open ask holds up only its own item (see 3). Across sessions the handoff is the printed
   `ddflow next` and `ddflow cadence`.
2. **Subagents.** One claimed item each where Goose runs several.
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
5. **Where the rules live.** Goose reads **`AGENTS.md`** and then **`.goosehints`** by
   default. `ddflow adopt` writes the managed block into both, because `CONTEXT_FILE_NAMES`
   is configurable and a project that has narrowed it would otherwise silently stop seeing
   the rules. `ddflow doctor` reports either copy drifting.

## MCP registration

**No project-level file exists.** Goose keeps MCP servers as *extensions* in a user-level
YAML — `~/.config/goose/config.yaml`, or `%APPDATA%\Block\goose\config\config.yaml` on
Windows. Add ddflow there:

```yaml
extensions:
  ddflow:
    type: stdio
    name: ddflow
    enabled: true
    cmd: uvx
    args: ["ddflow-mcp"]
    timeout: 300
```

Note `cmd`, not `command` — Goose's key differs from every JSON-based agent's, so this
block is not interchangeable with the others.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
