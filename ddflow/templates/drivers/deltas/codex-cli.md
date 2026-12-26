# Delta: OpenAI Codex CLI

The driver is `templates/drivers/implement-phase.md`. Read and follow it in full.

1. **Iteration.** One task per invocation; run with the autonomous flag (`codex
   --approval-mode never` / your configured headless mode) so ONE invocation drives its
   task to completion without operator prompts. End each invocation by printing the
   next `ddflow next` result and the `ddflow cadence` output — that print is the
   handoff to the next invocation, in a `while` wrapper (the operator's loop) when the
   runtime itself has no re-invocation.
2. **Subagents.** Codex 0.172.0 offers the model `spawn_agent` / `wait_agent` (seen in a probe,
   semantics unverified); parallel Codex processes are the verified route, and ddflow's leases make
   that safe.
3. **Asking the operator.** ddflow does not read a typed answer from this harness. Post the
   request at once as plain text with the command the operator can run in their own terminal,
   `ddflow approvals approve ID --digest DIGEST` (or `deny`; for a question
   `ddflow approvals answer ID --text ...`). A tier-3 act cannot be approved this way: the
   operator runs the refused act there themselves (`ddflow approvals show ID` names it). Say
   when it expires and what waits for it, and keep working. Wait in the background with
   `ddflow wait --approval ID`; with no background jobs, look at `ddflow approvals show ID`
   between steps, and wait in the foreground only when nothing else is left to do. While it is
   open, repeat it at the end of your turn. A turn that ends with it open leaves the way to
   resume: `ddflow pause ITEM --note 'waits for the operator' --next 'ddflow wait --approval
   ID'` (ITEM is the task that waits). Only when nothing else is left to do, put it in
   `request_user_input_async` where your session offers it, then run
   `ddflow approvals attest ID`, which records the answer.
4. **File references.** Plain paths.
5. **Instructions file.** Codex reads `AGENTS.md` — point it at the canonical driver.
6. **Sandboxing.** Codex may run with restricted filesystem access. Worktrees are created
   inside the repo by default (`worktree.root = ".ddflow/worktrees"`, git-ignored), so a
   sandbox limited to the project can reach them.

MCP registration in `~/.codex/config.toml`:

```toml
[mcp_servers.ddflow]
command = "python3"
args = ["-P", "-m", "ddflow", "--repo", ".", "mcp"]
```

**As a ddflow lane** (`ddflow lanes`, `spawn --run`): the descriptor's `[headless]` runs
`codex exec --model <m> --sandbox workspace-write --json` in the lane worktree with the task on
stdin, and a lane-private `CODEX_HOME` whose `config.toml` holds only ddflow's MCP server
(probed on 0.172.0, 2026-11-26). That home has no saved login, so the lane needs an API-key route;
a LAN or gateway route's endpoint is not handed to Codex yet (B7921b946e6), and resume is
the `codex exec resume <thread_id>` subcommand, which ddflow cannot launch yet
(XA-headless-resume-argv). With no reachable provider Codex waits for the network indefinitely,
so the lane watchdog ends it.

**Cross-family note:** a GPT reviewer does not satisfy gate 4 for a GPT author.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
