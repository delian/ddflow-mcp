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
3. **Asking the operator.** Ask in the chat and stop.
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

**As a ddflow lane:** not yet. The descriptor records the documented headless command (`agent -p --trust --approve-mcps --force --output-format stream-json`,
`--workspace` for the worktree), but no MCP door: the docs do not say where a lane-private
`mcp.json` would be read, so `ddflow lanes` refuses a cursor lane and names the gap until a probe
settles it.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
