# ddflow

<!-- ddflow:begin rules/work-queue ddflow=0.2.15 fmt=1 sha=4aac5eb5772c -->
## Work queue — ddflow

Work is a queue of **phases** and **tasks** with dependencies and write globs. The
event log in `.ddflow/events/` is the committed source of truth; all else is derived.

**Start with `ddflow_brief`** (MCP) or `ddflow brief` (shell): recovery, ready and
blocked work, and ranked lessons replace the lesson and rule files.

**Claim before you edit.** `ddflow_claim` leases the item in an isolated
worktree. An unclaimed edit can be destroyed by a parallel agent.

**Pre-file triage.** Before adding a task or bug: check for a duplicate or
closable overlap, check what is planned, reuse core modules and prior research,
ask the operator only for person-decisions; then file in the right phase (create
one if none fits) with `--needs` and `no-deps` when it has no prerequisite. A
bug's phase and `--needs` go on its fix task.

**Delegate implementation by default.** A control session creates or selects a triaged
item for each genuine implementation request, then follows `ddflow-delegate`; only
the plan's approved, nonblocking route starts. Greetings, status and read-only turns
create no item or lease. Managed workers implement their item and never delegate again.

Then: `ddflow_next` → `ddflow_claim` → work in the worktree → `ddflow_gate_status`
and satisfy each gate → `ddflow_merge` → `ddflow_complete`. Before ending: `ddflow stop`.

**Four rules are enforced, not requested:**

- A tool or reviewer that could not run is recorded `unavailable`, never `passed`.
- Every gate needs an outcome; silence is not a pass. An explicit
  `ddflow gate skip <id> <gate> --reason "..."` is the only way past one.
- Prefer another model family for reviews; another model is accepted (unless family-pinned),
  recorded as tier `model`. The author's own model never counts.
- A bug is not closed without a regression test that fails against the unfixed code.

**After a restart:** if the brief shows `RESUME LANES`, ask once, resume under the SAME
identity, heartbeat first; never touch `PEER_LIVE`.

**Record as you go:** operator words verbatim (`ddflow session prompt`), decisions,
bugs before fixes, and lessons after surprises.

**Before anything non-trivial:** `ddflow recall "<what you are about to do>"`.

**Companions:** `ddflow companions` lists gate tools; install only with agreement,
else record the gate `unavailable`.

**Exit codes:** `0` fine · `1` failure · `2` could not run / nothing to do · `3`
refused. Never treat `2` as `0`.

Full driver: [`docs/ddflow/drivers/implement-phase.md`](docs/ddflow/drivers/implement-phase.md) · per-agent notes: `docs/ddflow/drivers/deltas/`
<!-- ddflow:end rules/work-queue -->
