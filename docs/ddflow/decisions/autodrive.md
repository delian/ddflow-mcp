# Auto-drive: who performs refill and resume, what runs unattended, caps, pause and peers

Decision document for the task `AD-decide` (phase `P-autodrive`). It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-autodrive-answers`). The earlier naming answer is its own record (`ddflow decision show D-autodrive-tick-naming-2026-11-14`).

## D-autodrive-answers

status **accepted** · decided by operator 2026-11-14 (chat, question tool, relayed by the coordinator)

**Context.** The orchestrator coverage assessment (2026-11-14) found that `ddflow dispatch` lists starts only for lanes from approved launch templates and advisor moves, that `orchestrator.monitor` has no caller, and that the docstring of `monitor` (`ddflow/services/orchestrator.py`) cited a decision, `D-autofill-is-harness-pattern`, that was never recorded and that contradicts the ask (the control session needs refill and resume derived, not left to the harness). Six questions have a recommended default that only the operator can accept or change. The control-session duty list of 2026-11-13 (about 25 lanes, about 30 approval rounds) is the measure the phase has to beat.

### The questions and the operator's answers

| # | Question | Operator's answer (verbatim) | Decision |
|---|----------|------------------------------|----------|
| 0 | Name of the tick contract | "extend `ddflow dispatch`, no new tick verb" (D-autodrive-tick-naming-2026-11-14) | The contract is `ddflow dispatch --json` (schema `dispatch@2`); any arm or install step is a subcommand or action of `dispatch`. No new always-listed verb or MCP tool. |
| 1 | Who performs refill and resume | "Both: control session now, a mechanical actor later" | The control session PERFORMS refill and resume; ddflow ADVISES (an action list with exact calls). A mechanical actor (a daemon that launches harness-native agents unattended) comes later, is operator-only and belongs to `P-daemon`. |
| 2 | Which action classes run unattended on day one | "Mechanical plus refill and resume" | `recover`, `complete`, `verify`, `refill` and `resume` are `auto` inside the caps below. Everything else asks first: approvals (`approve-relay`), merges, `park`, `stop` and anything outward-facing. |
| 3 | Caps | "Accept: 8 actions per tick, 2 resumes per lane per hour, 4 launches per hour, chain cut at 6 items or the lane's budget" | Four knobs, defaults 8, 2, 4 and 6 (see below). |
| 4 | Chain cut | (same answer as 3) | A lane's ordered chain is cut at `chain_max_items` (6) or at the lane's estimated token budget, whichever comes first. |
| 5 | Pause | "Accept: pause is a recorded `dispatch.paused` flag that drains running lanes; ..." | Pause is a recorded flag (an event, replay-safe), not a process state. It DRAINS: running lanes finish the item they hold and release; no `refill`, `resume` or chain successor is issued while paused. The existing kill switch (D-dispatch-modes) stays the hard stop. |
| 6 | Peers | "... a controller acts only on lanes it controls and lists peers read-only" | Actions are scoped to lanes whose controller is the caller (or unowned and explicitly adopted). Other controllers' lanes appear in a read-only `peers` section; they never count as idle capacity and are never steered. |

Questions 3 and 4 and questions 5 and 6 were each answered in one reply.

### Rationale

- **Control session now.** Every harness the operator uses has a way to run a command and act on its output; none needs a ddflow-owned process. The control session already holds the operator's chat, so approvals stay with the operator (r-approval-chat-channel) and nothing leaves the project without consent (r-consent-outward). The contract returns exact calls, so the actor is replaceable.
- **Mechanical plus refill and resume.** Recover, complete and verify only record or re-check work that is already done or already owned. Refill and resume start or restart work inside the existing lease, gate and review pipeline, which is where the duty list spent most of its time. Approvals, merges and outward steps change the outside world or spend the operator's consent, so they keep asking.
- **Caps.** Every loop, retry and fan-out has a cap and a visible stop (r-bounded-everything). The numbers are the operator's, each a knob (r-everything-configurable), so a company can change them.
- **Drain, not kill.** A drained lane keeps its uncommitted work and its lease until it releases; a kill would orphan work (the 2026-11-13 restart left dozens of orphan worktrees).
- **Controller scope.** On 2026-11-13 a read printed RESUME for nine lanes owned by other sessions; two controllers would double-steer. Scoping to controlled lanes makes that impossible by construction.

### Knobs and defaults the later tasks add

This decision adds no knob; each later task declares its knob in `config_sections` (not the generated template), settable by file, `ddflow config`, one action on an existing family (the `dispatch` action) and a prompt example, with the default below.

| Knob | Default | Taken by |
|------|---------|----------|
| `[dispatch].actions_max` | 8 | AD-tick-contract |
| `[dispatch].act.<verb>` (`ask`, `auto`, `off`) | `recover`, `complete`, `verify`, `refill`, `resume` = `auto`; `approve-relay`, `park`, `stop` and every verb that merges or goes outward = `ask` | AD-tick-contract |
| `[dispatch].resume_per_lane_h` | 2 | AD-tick-contract (per-lane attempt circuit), AD-wake-conditions |
| `[dispatch].launches_per_h` | 4 | AD-tick-contract, AD-self-harness-fill |
| `[lanes].chain_max_items` | 6 | AD-lane-chain-model |
| `[lanes].chain_max_est_tokens` | unset (unknown is not unlimited) until estimates exist | AD-lane-chain-model, AD-refill-budget |
| `dispatch.paused` record (set and clear through a `dispatch` action; the exact verb is AD-tick-contract's to name) | not paused | AD-tick-contract (state), AD-chain-continue (no successor while paused), AD-acceptance (asserted) |
| `[dispatch].adopt_unowned` | no wider than `ask` (never adopt silently); the final default is AD-peer-scope's | AD-peer-scope |

What each later task takes:

- **AD-lane-chain-model**: the cut (6 items or the budget) and the chain order rule; no performer or actor concern.
- **AD-lane-chain-ledger**: records lane assignment and the controller of each lane, which scoping (answer 6) needs.
- **AD-tick-contract**: the verbs and their modes (answer 2), the caps (answer 3), the `paused` state (answer 5), actor-neutral action ids and fingerprint so a later mechanical actor consumes the same list, peers read-only (answer 6).
- **AD-peer-scope**: answer 6 in full.
- **AD-self-harness-fill**: refill rows for the control session's own harness, counted against `launches_per_h`.
- **AD-chain-continue**: the successor is named to a lane unless paused or the chain is cut.
- **AD-wake-conditions**: resume actions, bounded by `resume_per_lane_h`.
- **AD-refill-budget**: the lane budget half of the cut (answer 4).
- **AD-session-arm**, **AD-orchestrator-agent**: the control session is the performer; the orchestrator agent it arms performs the `auto` classes and relays the `ask` ones to the operator.
- **AD-tick-fastpath**, **AD-acceptance**: unchanged scope; the acceptance run asserts pause and the kill switch.

### Conflict check with earlier decisions

- **D-dispatch-modes** (per-project setting, default propose-only, kill switch, `schedule.max_parallel_tasks` as the cap): kept. Propose-only stays the default mode of the launcher; the new answers describe what the CONTROL SESSION does with the advice and add nothing that launches an agent from ddflow. The kill switch stays and `max_parallel_tasks` still caps slots; the new caps sit under it, never over it. No conflict.
- **D-daemons** (a daemon starts only from the listed kinds; the lane supervisor and `serve` are operator-only; restart backoff cap of 3): the later mechanical actor is exactly a lane supervisor that starts agents, so it is operator-only and stays in `P-daemon` (and the lane launcher with an operator-authored template). It is not built by this phase. No conflict; the answer extends D-daemons by saying what that actor may do unattended (the `auto` verbs above, inside the same caps) and what it may not.
- **D-no-daemon-r2** (and D-sched-no-daemon-r2, which restates it: ddflow starts an agent only through the lane launcher with an operator-authored template, per D-dispatch-modes): consistent. The control session is not a ddflow-started agent. Refill that launches a harness-native agent from the control session is the control session's own act. Unattended launching by ddflow stays behind the launcher template and `P-daemon`.
- **D-autofill-is-harness-pattern**: never recorded. The docstring citing it is corrected to cite D-autodrive-answers; the sentence "refill stays the harness wave-driver's call" is replaced by "the control session performs refill, ddflow advises".

### What stays blocked on P-daemon

Only the mechanical actor. No AD task builds it, so no AD task is blocked on `P-daemon`. Two later facts follow: (1) the unattended refill and resume of a daemon (launch without a control session) is out of scope for `P-autodrive` and for its kill date (2026-12-15); (2) when `P-daemon` lands, its supervisor consumes `dispatch@2` with the same ids, caps and modes, and an `ask` verb still waits for the operator. `AD-tick-contract` therefore keeps its schema actor-neutral, and `AD-session-arm` and `AD-orchestrator-agent` arm the control session only; a daemon arm kind is added by `P-daemon`, not here.

### Alternatives rejected

ddflow launching agents unattended now (needs `P-daemon` and operator-only templates); mechanical-only on day one (the coverage report's recommendation; the operator widened it to refill and resume); kill-only pause; controller acting on all lanes.
