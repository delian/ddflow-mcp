# ddflow

<!-- ddflow:begin rules/work-queue ddflow=0.2.13 fmt=1 sha=4b80d59ef7a2 -->
## Work queue — ddflow

Work here is a queue of **phases** containing **tasks**, with declared dependencies
and globs, managed by ddflow. The event log in `.ddflow/events/` is the committed
source of truth; everything else is derived.

**Start every session with `ddflow_brief`** (MCP) or `ddflow brief` (shell). It
returns work left from a crash, what is ready, why the rest is blocked, and
past lessons — replacing this project's lesson and rule files.

**Claim before you edit.** `ddflow_claim` leases the item in an isolated
worktree. An unclaimed edit can be destroyed by a parallel agent.

**Pre-file triage.** Before adding a task or bug: check for a duplicate, what is
planned and prior research; ask the operator only for person-decisions; file in the
right phase (new if none fits) with `--needs`, or `no-deps`. A bug's phase and
`--needs` go on its fix task.

Then: `ddflow_next` → `ddflow_claim` → work in the worktree → `ddflow_gate_status`
and satisfy each gate → `ddflow_merge` → `ddflow_complete`. Before ending: `ddflow stop`.

**Four rules are enforced, not requested:**

- A tool or reviewer that could not run is recorded `unavailable`, never `passed`.
- Every gate in the pipeline must carry SOME outcome before an item completes. Silence
  is not a pass; `ddflow gate skip <id> <gate> --reason "..."` is the way past one.
- Prefer a reviewer from another model family; a different model of the same family is accepted (unless pinned to `family`), recorded as tier `model`. The author's own model never counts.
- A bug is not closed without a regression test that fails against the unfixed code.

**After a restart:** if the brief shows `RESUME LANES`, ask the operator once (resume
all, pick, leave), then resume each lane under the SAME identity; never touch `PEER_LIVE`.

**Record as you go:** the operator's words verbatim (`ddflow session prompt`), a
decision when it is settled (`ddflow decision add --globs ...`), a bug before you fix
it, a lesson after any surprise.

**Before anything non-trivial:** `ddflow recall "<what you are about to do>"`.

**Companion tools** — `ddflow companions` lists those the gates expect (`roborev`,
`codeguide-mcp`, `context7`, a memory server). Install a missing one only if agreed,
else record that gate `unavailable`.

**Exit codes:** `0` fine · `1` failure · `2` could not run / nothing to do · `3`
refused. Never treat `2` as `0`.

Full driver: [`docs/ddflow/drivers/implement-phase.md`](docs/ddflow/drivers/implement-phase.md) · per-agent notes: `docs/ddflow/drivers/deltas/`
<!-- ddflow:end rules/work-queue -->
