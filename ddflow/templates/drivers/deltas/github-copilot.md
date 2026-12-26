# Delta: GitHub Copilot (CLI and coding agent)

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Three surfaces, two of them outside VS Code.** The VS Code extension reads
   `.vscode/mcp.json` — that is the `vscode` target, adopt it too. This delta covers the
   **Copilot CLI** (the `copilot` command) and the **cloud coding agent**.
2. **Iteration.** The CLI runs one request to completion; the cloud agent runs to a PR.
   Neither re-invokes itself, so the loop lives in **GitHub Actions**: a workflow step
   (or the coding agent's own run) calls the ddflow workflow, and the wave is one
   invocation — print `ddflow next` and `ddflow cadence` at the end of each turn as the
   handoff.
3. **Subagents.** Copilot Fusion does not support subagents. The cloud coding agent works in
   its own checkout, so set `worktree.enabled = false` for those runs: the isolation is
   already there, and a worktree inside an ephemeral clone is a directory the merge step
   cannot reach. The lease still stops the cloud agent and a local one taking one item.
4. **Asking the operator.** The cloud agent leaves the request in the PR, with its id, digest,
   expiry and what waits for it. In the CLI no chat answer is read from this harness. Post the
   request at once in a plain message with the command the operator runs in their own terminal,
   `ddflow approvals approve ID --digest DIGEST` (or `deny`; for a question
   `ddflow approvals answer ID --text ...`). A tier-3 act cannot be approved this way: the
   operator runs the refused act there themselves (`ddflow approvals show ID` names it). Say
   when it expires and what waits for it, and keep working. Wait in the background with
   `ddflow wait --approval ID`; with no background jobs, look at `ddflow approvals show ID`
   between steps, and wait in the foreground only when nothing else is left to do. While it is
   open, repeat it at the end of your turn. A turn that ends with it open leaves the way to
   resume: `ddflow pause ITEM --note 'waits for the operator' --next 'ddflow wait --approval
   ID'` (ITEM is the task that waits).
5. **Where the rules live.** `AGENTS.md`, or `.github/copilot-instructions.md`. The CLI
   also reads `CLAUDE.md` and follows `@relative/path` includes.
6. **Copilot Fusion (`copilot --model fusion`).** Fusion can route a task across
   models from several providers.
   - **Run one implementation step per turn.** After `ddflow claim`, give Fusion the
     implementation brief and the gate instructions. Check the worktree diff after
     the turn because edits from a discarded draft remain on disk. Continue with the
     remaining gates from `ddflow gate status`.
   - **Run the review gates.** Fusion's internal critique provides no reviewer identity
     or verdict in the event log. Run `rubber_duck` and `critic` through `ddflow review`.
   - **Record the author as Fusion.** Use `ddflow complete <item> --model fusion`. Add
     the provider families your plan uses to the `fusion` entry in `[agent].routers`.
     Use the `auto` entry for a bare `auto` author. A legacy `hydrafusion` author
     matches both `fusion` and `hydrafusion` if both entries are present, so fill both
     sets. Every matching entry needs a populated set. A reviewer counts as independent
     only when its family is outside the combined set. `ddflow doctor` identifies
     shipped router names your project map does not cover. These names are treated
     as routers with an unknown provider pool. If a project uses one of these names
     for a single-family model, remove matching entries from `[agent.routers]` and map
     that exact model name in `[agent.families]`.

## MCP registration

Written automatically into `.github/mcp.json` — the committed, shared file, rather than
the `.mcp.json` the CLI also searches for upward from the working directory:

```json
{ "mcpServers": { "ddflow": {
    "type": "local", "command": "uvx", "args": ["ddflow-mcp"], "tools": ["*"] } } }
```

`type: "local"` is what Copilot calls a stdio server, and **`tools` is an allowlist** —
without it a server's tools are registered and never offered. `["*"]` means all of
ddflow's.

**The cloud coding agent is configured in the repository's own settings**
(*Settings → Copilot → Coding agent → MCP configuration*), not by any file in the repo.
That is a one-time manual step no adopter can perform for you; paste the same JSON there.

**As a ddflow lane** (`ddflow lanes`, `spawn --run`): the descriptor's `[headless]` runs `copilot
--model <m> --allow-tool write --allow-tool shell --allow-tool ddflow --deny-tool 'shell(git push)'
--output-format json` in the lane worktree with the task on stdin, and a lane-private `COPILOT_HOME`
whose `mcp-config.json` holds only ddflow's MCP server (probed on 1.0.116, 2026-11-26). The home holds
no GitHub login: a lane needs a token variable or a BYOK provider; a route lane hands over its
endpoint as `COPILOT_PROVIDER_BASE_URL` with `COPILOT_PROVIDER_TYPE=openai` (and any configured
route key as `COPILOT_PROVIDER_API_KEY`; keyless routes need no key variable). ACP is a separate
lane transport (COP-acp-lane).

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
