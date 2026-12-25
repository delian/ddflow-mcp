# Delta: Replit Agent

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** Replit Agent runs long autonomous sessions: keep going inside one — claim
   an item, run its gates to the merge, re-read `ddflow next`, repeat — until nothing is
   ready; an open ask holds up only its own item (see 4); one claimed item at a time.
   `ddflow next` printed at the end of each session is the handoff.
2. **Worktrees off.** A Replit workspace is already an isolated environment, and git
   worktrees inside it add a directory the merge step cannot reach. Set
   `worktree.enabled = false`.
3. **Subagents.** None. The lease is what stops two sessions taking one item.
4. **Asking the operator.** ddflow reads no chat answer from this harness. Post the request at
   once in a plain message with the command the operator runs in their own terminal,
   `ddflow approvals approve ID --digest DIGEST` (or `deny`; for a question
   `ddflow approvals answer ID --text ...`). A tier-3 act cannot be approved this way: the
   operator runs the refused act there themselves (`ddflow approvals show ID` names it). Say
   when it expires and what waits for it, and keep working. Wait in the background with
   `ddflow wait --approval ID`; with no background jobs, never wait in the foreground: look at
   `ddflow approvals show ID` between steps. While it is open, repeat it at the end of your
   turn.
5. **Where the rules live.** **`replit.md`** at the project root — Replit's own
   convention, auto-detected, and it must be at the root. `ddflow adopt` writes the managed
   block into `replit.md` as well as `AGENTS.md`, preserving anything already in it, and
   `ddflow doctor` reports either copy drifting.

## MCP registration

**No repo-level MCP file exists.** Replit configures MCP entirely in the web UI
(*Integrations → MCP Servers for Replit Agent*), and its documented model is **remote
servers added by URL**, not local stdio processes. ddflow's server is stdio, so on Replit
the practical route is the **CLI**: `ddflow brief`, `ddflow next`, `ddflow claim`, which
needs no MCP client at all.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
