# Delta: OpenHands

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** OpenHands runs autonomous multi-step sessions: keep going inside one —
   claim an item, run its gates to the merge, re-read `ddflow next`, repeat — until nothing
   is ready; an open ask holds up only its own item (see 4); one claimed item at a time.
   `ddflow next` printed at the end of each session is the handoff.
2. **Worktrees.** A hosted OpenHands runtime is already an isolated checkout — set
   `worktree.enabled = false` there. Locally, leave them on.
3. **Subagents.** Microagents are context, not parallel workers. Parallelism is a second
   OpenHands session on a different item, kept apart by the lease.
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
5. **Where the rules live.** `AGENTS.md` at the repo root, read automatically. Repository
   microagents live under `.openhands/microagents/` (or `.openhands/skills/`); a
   one-line microagent pointing at `AGENTS.md` is better than a second copy.

## MCP registration

**No project-level MCP file is written.** OpenHands' current documented path is the UI
— *Settings → MCP* — so that is where the server goes. A `config.toml` `[mcp]` section also exists:

```toml
[mcp]
stdio_servers = [
    {name="ddflow", command="uvx", args=["ddflow-mcp"]},
]
```

OpenHands' own docs label the stdio form development/testing only and not recommended for
production, and do not state a required repository path for `config.toml`. That is why it
is documented here rather than generated: ddflow does not write a config its vendor calls
unsupported.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
