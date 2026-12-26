# Delta: Aider

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ.

1. **No MCP.** Aider has no MCP client support, so ddflow is driven from the **shell**
   here: `ddflow brief`, `ddflow next`, `ddflow claim`, `ddflow gate run`,
   `ddflow complete`. That is the complete surface — the CLI is primary and every MCP
   tool maps onto it.
2. **Iteration.** Within one Aider session run one claimed task to completion; Aider
   edits and commits directly, so claim BEFORE you start: `ddflow claim <id>`. End the
   session by printing the next `ddflow next` + `ddflow cadence` output — across
   sessions that print is the handoff, and the operator's loop is what repeats it.
   Aider itself has no loop or parallel worker, so keep it out of waves.
3. **Subagents.** None. Parallelism means a second Aider process on a different item; the
   lease keeps them apart.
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
5. **Where the rules live.** Aider has no `AGENTS.md` convention. It loads a read-only
   context file you name yourself:

   ```yaml
   # .aider.conf.yml
   read:
     - AGENTS.md
   ```

   **`ddflow adopt` adds that entry for you**, merging into any `read:` list already there
   rather than replacing it. **Without it Aider never sees the queue rules at all** — it
   discovers no instruction file, so this is the one agent where doing nothing is silent
   total failure rather than degraded behaviour. `ddflow doctor` reports a
   `.aider.conf.yml` that has stopped listing it.

## MCP registration

None — there is nothing to register. The commit hook `ddflow adopt` installs still works,
which is what enforces "claim before you edit" regardless of the agent.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
