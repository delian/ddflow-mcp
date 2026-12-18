"""The `[recover]` section: bounded clean recovery, not an agent-launch controller.

Re-exported automatically from `ddflow.config`. The separate `[recovery]` section governs
what a new control session resumes; this section governs the bounded recovery actuator.
"""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("recover")
@dataclass
class RecoverConfig:
    """The existing recovery sweep's explicit effects, attempt caps and lifecycle guards."""

    enabled: bool = knob(
        True,
        doc="Master switch for recovery side effects (default true). Observation and plans remain available. false, or the existing .ddflow/local/recovery.stop marker, prevents every permit/apply action. A disabled stop is never reported as healthy.",
    )
    auto: str = knob(
        "safe",
        doc="How recovery treats actions classified SAFE_AUTO: 'safe' (default) applies only the existing bounded, fenced effects; 'propose' shows every such action as PROPOSE and never applies it. 'propose' is the strictest interpretation for a typo. No background resume is launched.",
        choices=("safe", "propose"),
        strictest=("propose", "every safe-looking step is shown only, never executed"),
    )
    max_attempts: int = knob(
        2,
        doc="Maximum safe expiry/resume attempts per item (default 2). A cap requires an operator plan for that item and does not block independent items. Attempts are counted once per actual lease identity/effect, not per job, proposal or repeated apply. 0 refuses new expire/resume attempts while retaining cleanup proposals.",
        check=int_at_least(0),
    )
    grace_s: int = knob(
        3600,
        doc="Seconds allowed after a recovery/resume action for an evidence-bearing progress event (default 3600). A gate outcome, merge or branch sync counts; an unrelated job does not. 0 requires that progress at the attempt timestamp. Unknown progress does not count as healthy.",
        check=int_at_least(0),
    )
    breaker_failures: int = knob(
        3,
        doc="How many distinct resume attempts must finish grace_s without progress during breaker_window_s before the recovery circuit opens (default 3). While open, plans remain readable but no new safe effect is applied. 0 disables that circuit without changing the enabled kill switch.",
        check=int_at_least(0),
    )
    breaker_window_s: int = knob(
        3600,
        doc="The sliding interval, seconds, in which grace-expired, progressless resume attempts count toward the circuit breaker (default 3600). 0 disables window-based opening. Expired evidence ages out; unrelated jobs and repeated apply verbs do not renew or enlarge it.",
        check=int_at_least(0),
    )
    abandon_stale_behind: int = knob(
        0,
        doc="Minimum positive behind-count for safe stale-backlog abandonment. 0 allows it for any positive branch-behind count that has no code-bearing behind work or merge-ready commits. This changes drift policy only; it does not allow dirty/unmeasurable/adopted/live trees, unowned hosts or a cap bypass.",
        check=int_at_least(0),
    )
    owners: str = knob(
        "own",
        doc="Whose lanes recovery may act on: 'own' (default) only those this coding agent owns on this clone; 'any' any agent's. The automatic pass also needs the owner provably dead on this host and pid namespace; other lapsed leases are only proposed. The explicit `recover --apply` (CLI and MCP) follows it too: a lane with no coding agent on record, another agent's or a user-run session's is skipped and named. `recover --apply --owners any` widens one call.",
        choices=("own", "any"),
        strictest=("own", "only this coding agent's own dead lanes are freed"),
    )
    trigger_max_actions: int = knob(
        25,
        doc="The automatic recovery pass that a session start and `brief` start in the background: how many actions one pass applies at most (default 25). It applies job_end, record_unavailable and requeue, and expires the lapsed lease of a clean tree whose lane `owners` allows; it changes no tree or branch. The rest wait for a later pass. 0 turns the automatic pass off. `enabled`, `auto` and the recovery.stop file apply to it too.",
        check=int_at_least(0),
    )
    trigger_interval_s: int = knob(
        300,
        doc="Minimum seconds between two automatic recovery passes on this machine (default 300). A pass is started only when something is owed. 0 allows one at every session start or brief that finds something.",
        check=int_at_least(0),
    )
    trigger_budget_s: int = knob(
        120,
        doc="Seconds one automatic recovery pass may spend applying (default 120): no new action starts past it, the rest wait for a later pass. 0 applies nothing.",
        check=int_at_least(0),
    )
