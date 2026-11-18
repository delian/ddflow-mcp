# Delta: OpenAI Codex CLI

The driver is `templates/drivers/implement-phase.md`. Read and follow it in full.

1. **Iteration.** One task per invocation; run with the autonomous flag (`codex
   --approval-mode never` / your configured headless mode) so ONE invocation drives its
   task to completion without operator prompts. End each invocation by printing the
   next `ddflow next` result and the `ddflow cadence` output — that print is the
   handoff to the next invocation, in a `while` wrapper (the operator's loop) when the
   runtime itself has no re-invocation.
2. **Subagents.** None. Use parallel Codex processes; ddflow's leases make that safe.
3. **Asking the operator.** Plain text, then stop.
4. **File references.** Plain paths.
5. **Instructions file.** Codex reads `AGENTS.md` — point it at the canonical driver.
6. **Sandboxing.** Codex may run with restricted filesystem access. Worktrees are created
   inside the repo by default (`worktree.root = ".ddflow/worktrees"`, git-ignored), so a
   sandbox limited to the project can reach them.

MCP registration in `~/.codex/config.toml`:

```toml
[mcp_servers.ddflow]
command = "python3"
args = ["-m", "ddflow", "--repo", ".", "mcp"]
```

**Cross-family note:** a GPT reviewer does not satisfy gate 4 for a GPT author.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
