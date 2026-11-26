# Optimizer, affinity and aversion: answers to OPT-decide

Decision document for the task `OPT-decide`. It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-optimizer-answers`).

## D-optimizer-answers: Optimizer, affinity and aversion: answers to OPT-decide

status **accepted** · decided by unrecorded · recorded by Monster3-ddflow-7267fe

**Context.** Operator answers 2026-11-01 via AskUserQuestion; all recommended except (4), where the operator chose automatic switch-on instead of an operator-made switch.

**Decision.** (1) Tags are plain strings affinity:<key>[@weight] and aversion:<key>[@weight], weight 1-100 default 50, preferred only; a hard rule belongs in needs or globs. (2) The affinity: and aversion: prefixes are reserved and validated at filing like wave:. (3) Total affinity bonus capped at 30 percent of the task's estimate; makespan guard plus 10 percent, beyond either the round falls back to the plain order. (4) The new optimizer (v2) is switched ON AUTOMATICALLY once the OPT-simulate replay passes its gate (beats v1 on conflicts or waits within the makespan guard). (5) Text similarity above a high threshold is a duplicate warning, below it an affinity term. (6) Co-change coupling from git history is on, cached by commit sha.

**Alternatives rejected.** Signed-weight tags; dedicated fields; warn-only prefix; tighter or looser caps; operator-switched v2 (the recommendation); per-project opt-in.

Governs: `ddflow/core/schedule/**`, `ddflow/adapters/optimizer*`, `ddflow/services/swarm/score.py`, `docs/ddflow/decisions/optimizer*`
