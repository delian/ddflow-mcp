# Delta: Qwen Code CLI

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **Iteration.** One request runs to completion of one task. Across requests the handoff is
   the printed `ddflow next` and `ddflow cadence` — nothing persists, print both at the end
   of every turn. Within the request, keep going through claim, the gates and the merge; the
   request ends when the merge lands or only an open ask is left (see 3).
2. **Subagents.** One claimed item each.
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
5. **Where the rules live.** Qwen Code's default context file is **`QWEN.md`**, and it
   reads `AGENTS.md` when present. `ddflow adopt` writes the managed block into BOTH — the
   rules themselves, not a pointer, because a link is only followed if the agent chooses to
   follow it. `ddflow doctor` compares every copy against one generator and reports drift,
   so the duplication is owned by a check rather than by you.

## MCP registration

Written automatically into `.qwen/settings.json` (Qwen Code keeps the `mcpServers` settings shape of
the retired Gemini CLI it was forked from):

```json
{ "mcpServers": { "ddflow": { "command": "uvx", "args": ["ddflow-mcp"] } } }
```

Per-server `timeout` and `trust` keys are also supported; `trust: true` skips the
confirmation prompt for every call, which is a decision about this project, not a default
ddflow should make for you.

**As a ddflow lane** (documented, not run): the descriptor's `[headless]` runs `qwen --model <m>
--approval-mode yolo --output-format stream-json` in the lane worktree with the task on stdin, and a
lane-private `QWEN_HOME` whose `settings.json` holds only ddflow's MCP server and
`security.auth.selectedType = openai`. The home holds no Qwen login, so the lane needs
`OPENAI_API_KEY`/`OPENAI_BASE_URL`; a route's own key and endpoint are not handed over yet
(B7921b946e6). `--max-session-turns` caps a run (exit 53). No probe has run: every fact is
`documented`.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
