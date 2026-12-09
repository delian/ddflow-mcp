# Goal loop scope (GDD-decide)

Decision record: `D-goal-loop-hybrid-answers-2026-12-06`.

## The operator's answer (2026-12-06, AskUserQuestion)

GDD-decide -> "Extend P-autopilot" (goal runs fold into P-autopilot's levels and
caps). Recorded effect (1): the goal-driven loop (phase P-goal-loop, tasks GDD-*)
extends P-autopilot. It uses P-autopilot's autonomy levels, class table, budget and
kill switch and gets no autonomy model of its own. A level raise stays the
operator's act, and D-autopilot's caps stand unless the operator widens them later.

## What it means for the GDD-* tasks

No new phase and no second autonomy model. Needs now added (each id verified to
exist):

| Task | Added needs | Why |
| --- | --- | --- |
| GDD-driver | AP-classes | a goal run acts as a class in the class table |
| GDD-stop | AP-classes (already AP-kill, AP-budget) | stop reads the class limits |
| GDD-goal-safety | AP-classes, AP-budget, AP-kill | mandatory caps are P-autopilot's caps and kill switch |

Unchanged (no autonomy, budget or kill switch concern): GDD-intake, GDD-plan,
GDD-verify, GDD-goal-scope, GDD-drift, GDD-replan, GDD-report, GDD-eval,
GDD-agent-facts, GDD-descriptor-keys, GDD-verifier-contract. They reach P-autopilot
through GDD-driver and GDD-stop.

## Proposed defaults (NOT YET CONFIRMED BY THE OPERATOR)

The operator did not answer these. They are proposals for him to confirm later;
until then they are working assumptions and every one stays configurable.

- Plan-confirm and proposal-adopt checkpoints stay with the operator
  (D-goals-principles, PL-proposed-intake). A goal plan is PROPOSED until confirmed.
- Merge follows the normal gates; a goal run never bypasses or skips a gate.
- Default stop criteria: all key results met, budget spent, K=3 completions without
  progress on any key result, or the kill switch.
