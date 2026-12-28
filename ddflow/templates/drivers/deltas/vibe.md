# Delta: Mistral Vibe

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** One request runs to completion of one task. Within the request, keep going
   through claim, the gates and the merge; the request ends when the merge lands or only an
   open ask is left (see 3).
2. **Subagents.** Vibe spawns subagents through its built-in task tool; custom subagents
   are `agents/*.toml` files.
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
5. **Where the rules live.** `AGENTS.md`. Vibe reads `AGENTS.md` from the user home and
   the project directories up to the trust root; no separate rules surface is written.

## MCP registration

`adopt` writes `.vibe/config.toml` automatically. Vibe's `[[mcp_servers]]` array holds a
stdio entry (`toml.mcp_servers`); `adopt` resolves the launcher for the installed ddflow —
its own interpreter and package dir, not the system `python3` — so a venv or `uv tool`
install works without the system interpreter:

```toml
[[mcp_servers]]
name = "ddflow"
command = "<ddflow's python>"
args = ["-P", "-m", "ddflow.surfaces.mcp"]
env = { PYTHONPATH = "<the package dir>" }
```

Vibe reads the project file after the trust step (`trusted_folders.toml`), so a lane home
pre-trusts the worktree.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
