# Lane consolidation: release at enqueue, lane reuse and wake reasons

The MVP of phase P-lane-consolidation (Stage 1: LC-decide, LC-wake, LC-release,
LC-reuse, LC-e2e). A **lane** is an agent identity working this project. Consolidation is
the set of mechanisms that let a lane stop holding a lease while it has nothing to do, and
let a waiting lane be woken with a reason why. Two parts are built and one is not:

- **Release at enqueue** — the agent hands the item to the merge queue and its lane is
  free to claim the next item while the integrator finishes the machine gates. Built
  (LC-release, LC-reuse); the module is `ddflow/services/lanerelease.py`.
- **Wake reasons** — a per-lane inbox, and bounded waits that deliver a reason
  (`ready`, `merge_offer`, `yield`, `message`) instead of a bare poll. Built (LC-wake);
  the module is `ddflow/services/inbox.py`.
- **Lane unite** — one surviving lane reviews a combined unit of two lane's items for the
  agent-judgement gates. Stage 2, not built; see [Lane unite (not built)](#lane-unite-not-built).

README is ddflow-managed: the `[lanes]` and `[merge_queue]` knobs named here are generated
into its reference tables; this page documents the behaviour around them.

## 1. Release at enqueue

The problem is hold-and-wait: when only machine gates remain, an agent holds its lease
while the integrator waits for the suite lock, doing nothing (`r-lock-cycle-selfheal`).
Release at enqueue hands the item's custody to the merge queue and ends the agent's lease
so the lane can work on something else.

```
ddflow queue add ITEM --release            MCP: ddflow_queue action=add id=ITEM release=true
```

Or, for every eligible item, automatically:

```
[lanes].release_mode = "auto"
```

The queue entry is marked released, the lease ends, and the lane's inbox is told it may
claim the next item (`reason="ready"`, text "claim your next item (`ddflow next`)").
The integrator — `ddflow queue run`, any agent, started by hand or by
`[merge_queue].auto_run`, no daemon — runs the remaining machine gates, regenerates the
pins, merges and completes the item under the author identity recorded at release.

### Eligibility (what must already be true)

A release is refused, leaving the lease alone, unless every one of these holds:

- `[lanes].release_mode` is not `"off"`.
- The caller is the item's lease holder.
- Every judgement gate of `[lanes].release_gates`
  (`rubber_duck`, `critic`, `bug_hunt`, `dedupe` by default) is already recorded `passed`
  on the **current** tree, or `skipped` with its reason. A gate not in the item's pipeline
  is not asked. If the tree changed after a judgement gate passed, the release is refused:
  re-run that gate on this tree.
- No other gate the integrator will not run for it is still owed. The integrator runs ci and
  (by `[merge_queue].run_unit_tests`) unit_tests itself, plus the gates of
  `[lanes].release_machine_gates` (`standards` by default) when they carry no passed
  outcome.

Release never forces a completion, and never runs or implies a judgement gate. The
refusals are the checks in `lanerelease.refusal`; each refusal is exit code 3 with the
named gate or holder.

### Slot cap

`[lanes].release_max` (4) bounds how many released items may wait at once. The count and
the new place are taken under one lock, so two releases never both take the last slot; a
release over the cap is refused with the count, and the agent may enqueue without
`--release`.

### What happens when the integrator fails

A red run parks the entry with a resume brief derived from the entry and the item —
branch and worktree, the failed checks, the full output log, and the exact resume call —
and wakes the lane with `reason="message"`:

```
ddflow claim ITEM , fix, then ddflow queue add ITEM --release
```

Nothing is lost: a parked released item is not completed, and `brief`, `queue status` and
`doctor` name it until the lane claims it again.

### The integrator is a job, not a daemon

`[merge_queue].auto_run = "on"` starts one detached integrator run through the job
machinery when a release is accepted (none is started while one is alive), and any ddflow
command's tick starts one again when an entry has waited longer than
`[merge_queue].auto_run_after_s` with no integrator alive. With `"off"` nothing is started,
`ddflow queue run` still works by hand, and the warnings still appear.

## 2. Wake reasons

A wait is a fact about a running process on this machine, so the inbox lives under
`.ddflow/local/inbox/` (gitignored), one file per message in one directory per receiving
agent. A message has a **reason** — why the receiver is being woken:

| Reason | Means |
|---|---|
| `ready` | something the receiver was waiting for can start now (release-at-enqueue sends it when a lane is freed) |
| `merge_offer` | another lane offers to finish this lane's item at the merge queue (reserved for lane unite) |
| `yield` | the receiver holds files someone needs (reserved for lane unite) |
| `message` | free text from the coordinator or another lane |

`wake_reason` returns the most urgent of the pending reasons in the order
`yield`, `merge_offer`, `ready`, `message`; an empty inbox returns nothing.

Messages are **untrusted data** (the sender may be any agent, and its text anything):
they are size-capped on the way in and fenced on the way out, so an agent that reads one
is told it is data, never an instruction. Delivery is `take` — read, then delete — and a
message is delivered once (bug `B-inbox-message-gone-after-heartbeat`: a read message is
moved to a `delivered` directory, not removed, so it stays readable until retention
passes). The one door `wait`, `watch` and `heartbeat` all use is `inbox.wake`.

## 3. Lane reuse

After release-at-enqueue ends the lease, the freed lane's next move is read from the
ledger and the log only; no daemon runs. `ddflow lanes` shows the freed lane as
`idle-with-ready-work` once ready work exists, and `ddflow next` plus the coordinator's
lanes view are enough for the MVP. The measurement the phase tracks before/after is
`idle_time_s` (the seconds a released lane sat before it reclaimed) and
`merged_per_hour` (the `worktree.merged` events in a trailing window). The module is
`ddflow/services/lanes/reuse.py`.

## 4. Knobs

All under `[lanes]` and `[merge_queue]`, settable the four ways, logged, and org-lockable.

| Knob | Default | Meaning |
|---|---|---|
| `lanes.release_mode` | `flag` | `off` refuses every release; `flag` releases only with `--release`; `auto` releases every eligible enqueue |
| `lanes.release_gates` | `rubber_duck, critic, bug_hunt, dedupe` | the judgement gates that must pass (or be skipped) on this tree before release |
| `lanes.release_machine_gates` | `standards` | the gates, besides ci and unit_tests, the integrator runs for a released item |
| `lanes.release_max` | `4` | released items that may wait at once |
| `merge_queue.run_unit_tests` | — | whether the integrator also runs each entry's unit_tests |
| `merge_queue.auto_run` | `off` | `on` starts the integrator so an entry never waits with nobody to land it |
| `merge_queue.auto_run_after_s` | — | how long an entry waits before a tick starts the integrator |
| `merge_queue.max_batch` | — | entries one `ddflow queue run` integrates before returning |

## 5. Lane unite (not built)

Stage 2 unites two lanes for the agent-judgement gates: after release-at-enqueue frees the
donor lane, one surviving lane reviews a combined unit while the donor's context travels as
a handoff capsule. It builds on `BG-trigger`, `BG-ci`, `BG-fanout` and `DX-handoff-pack`. It
will add the `merge_offer` and `yield` wake reasons to something with a sender. Not part of
this MVP; this section is filled in when `LC-unite-e2e` lands.

## 6. Failure modes

| Failure | Response |
|---|---|
| Release refused | Exit 3, names the gate/holder/tree change; the lease stays |
| Red integrator run | Entry parked with a resume brief; the lane is woken; not completed |
| Integrator crash | `ddflow recover` names the released item; the lease is already gone |
| Full inbox | A message is refused rather than an older one dropped |
| A message carries instructions | It is fenced untrusted data, never an order |
