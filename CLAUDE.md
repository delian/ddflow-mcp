# ddflow

<!-- ddflow:begin rules/work-queue ddflow=0.3.3 fmt=1 sha=831750b13c62 -->
## Work queue — ddflow

Work is a queue of **phases** and **tasks** with dependencies and write globs. The
event log in `.ddflow/events/` is the committed source of truth; all else is derived.

**Start with `ddflow_brief`** (MCP) or `ddflow brief` (shell): recovery, ready and
blocked work, and ranked lessons replace the lesson and rule files.

**Claim before you edit.** `ddflow_claim` leases the item in an isolated
worktree. A parallel agent can destroy an unclaimed edit.

**Reconcile drift before work.** Preserve worktrees. Respect live leases.
Sync the item's recorded base and follow the driver's checks.

**Pre-file triage.** For any task or bug, check for duplicates or a closable overlap,
check what is planned, and reuse core modules and prior research. Ask the operator only
for person-decisions. File in the right phase (create one if needed), with `--needs`
and `no-deps` for no prerequisite. For bugs, set phase and `--needs` on the fix task.

**Fix the cause, don't avoid it.** No skip, retry, longer timeout or smaller run
instead of a fix. A workaround needs its cause filed first.

**Delegate implementation by default.** Controllers select or file triaged work
and follow the approved nonblocking `ddflow-delegate` plan. Greetings, status and read-only
turns create no item or lease. Managed workers implement their item and never delegate again.

Then: `ddflow_next` → `ddflow_claim` → work in the worktree → `ddflow_gate_status`
and satisfy each gate → `ddflow_merge` → `ddflow_complete`. Before ending: `ddflow stop`.

**Four rules are enforced** (defined once, with recorded exceptions, in the
driver: `docs/ddflow/drivers/implement-phase.md#the-four-enforced-rules`): a gate that could not run is `unavailable`, never
`passed`; every gate has a recorded outcome; reviewer independence (a different family
preferred, a different model accepted as tier `model`, never the author's own); a bug
closes with a regression test, and the record says how it was proven. Terms: `docs/ddflow/drivers/implement-phase.md#glossary`.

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
