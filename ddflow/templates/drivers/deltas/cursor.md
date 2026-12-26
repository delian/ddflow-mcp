# Delta: Cursor

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** Cursor's Agent runs one request to completion; there is no persistent
   loop. Inside that request do ONE task, then end your reply with the output of
   `ddflow_next` and `ddflow_cadence` — nothing persists those between requests, so
   printing them IS the handoff to the next request. The operator row of a wave (what
   reads `next` and hands tasks out) is the place for a Cursor **Background Agent**:
   it plans which item is next; execution and merging follow via background chat
   rounds, and the handoff print carries across them.
2. **Subagents.** Cursor has no worktree-isolated subagent. Two routes to parallelism,
   both safe because ddflow's leases coordinate *processes*:
   - open a second Cursor window on the same repo, or
   - run `cursor-agent` / another agent in a terminal on a different task.
   Each one claims its own item and gets its own worktree. Do not hand two tasks to one
   Cursor session and expect isolation — there is none.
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
4. **File references.** `@file` / `@folder` in chat; plain paths in tool calls.
5. **Where the rules live.** Cursor's precedence is
   *Team Rules > Project Rules > User Rules > `.cursorrules` > `AGENTS.md`*, so
   `ddflow adopt --agents cursor` writes **`.cursor/rules/ddflow.mdc`** with
   `alwaysApply: true` as the binding copy, and `AGENTS.md` as the fallback. Both carry
   the same text from one source.
6. **Background Agents.** A Cursor Background Agent works in its own cloud checkout. Set
   `worktree.enabled = false` for those runs — the isolation a worktree would provide is
   already there, and creating one inside an ephemeral clone just adds a directory the
   merge step cannot reach. The lease still does its job: it stops a background agent
   and a local one taking the same item.

## MCP registration

Written automatically into `.cursor/mcp.json`:

```json
{ "mcpServers": { "ddflow": { "command": "uvx", "args": ["ddflow-mcp"] } } }
```

Cursor reads project MCP from `.cursor/mcp.json` and user-level MCP from
`~/.cursor/mcp.json`. The project file is the one to commit, so every contributor and
every Background Agent gets the same server without setup.

Enable the server in **Settings → MCP** the first time; Cursor requires explicit
approval for a newly-seen server, which is a per-machine step no config file can do for
you.

`ddflow harness doctor cursor` checks that the registered command can start, and lists the
enable step above as NOT VERIFIED: that approval lives in your home, which ddflow does not read.

## Hooks

`ddflow adopt --agents cursor` writes the prompt-capture hook (`beforeSubmitPrompt`) into
`.cursor/hooks.json`; `ddflow hooks install --harness cursor` installs the other five (session
start, pre-tool, pre-compact, stop, session end). The writer is the shared flat-list one, so
`ddflow harness doctor cursor` names any hook still missing.

**As a ddflow lane:** not yet. The descriptor records the documented headless command (`agent -p --trust --approve-mcps --force --output-format stream-json`,
`--workspace` for the worktree). The probe showed WHERE `agent mcp list` reads MCP:
`HOME/.cursor/mcp.json` (`CURSOR_CONFIG_DIR` does not move it), so the candidate lane door is
`<lane HOME>/.cursor/mcp.json`. Whether a headless `agent -p` run also loads it is NOT verified: both
probe runs stopped at the authentication check, and a run with no stored login needs `CURSOR_API_KEY`.
Writing the door is `XA-lane-home-dir-door`; until it lands and an authenticated headless probe shows
the server starting, `ddflow lanes` refuses a cursor lane and names the gap.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
