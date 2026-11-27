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
3. **Subagents.** None with worktree isolation. The cloud coding agent already works in
   its own checkout, so set `worktree.enabled = false` for those runs: the isolation is
   already there, and a worktree inside an ephemeral clone is a directory the merge step
   cannot reach. The lease still stops the cloud agent and a local one taking one item.
4. **Asking the operator.** CLI: ask and stop. Cloud agent: leave it in the PR.
5. **Where the rules live.** `AGENTS.md`, or `.github/copilot-instructions.md`. The CLI
   also reads `CLAUDE.md` and follows `@relative/path` includes.
6. **HydraFusion (`/experimental`).** It is selected like a model but routes each task
   across models from several providers, so it has no single family.
   - **Drive it per step, not per phase.** GitHub tunes the preview for first-turn,
     single-prompt tasks; its multi-turn sessions come later. So: `ddflow claim`, then
     ONE HydraFusion turn for `implement` with the brief and the gate's instructions in
     the prompt, then the remaining gates from `ddflow gate status` — not the whole
     loop in one conversation.
   - **Its internal critique is not gate evidence.** HydraFusion may have a model from
     another family review its own draft, but that review never reaches the queue: no
     model, no verdict, nothing to audit. `rubber_duck` and `critic` still run through
     `ddflow review`.
   - **Author model.** `complete --model hydrafusion` refuses until `[agent].routers`
     lists the families your plan routes it to (GitHub publishes no fixed roster), e.g.
     `routers = { hydrafusion = ["anthropic", "openai", "google"] }`. A reviewer counts
     as independent only when its family is outside that whole set.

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
no GitHub login: a lane needs a token variable or a BYOK provider; a route endpoint is not handed over
yet (B7921b946e6). ACP is a separate lane transport (COP-acp-lane).

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
