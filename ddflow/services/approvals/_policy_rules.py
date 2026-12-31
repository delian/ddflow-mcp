"""What the standing approval rules (`policy`) may answer, and when: `RULES`, one verb each with a named
predicate over facts ddflow computes, and the window the operator opened for them. Import `policy`, not this
file: the two load each other."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ...config import Config
from ...core import clock
from ...core.admission import is_shared
from ...core.globs import inside
from ...core.handlers.asks import ANSWERED, APPROVAL, APPROVED, asks_of
from ...core.records.gates import COVERAGE_GAP_OUTCOMES, GateOutcome
from .. import gate_accept as GA
from .. import pins as PN
from .. import pins_derived as PD
from ..gates import review_debt as RD
from ..gates.defs import required_gates
from ..gates.failed_gate import skipped_after_failure
from . import question as Q
from . import review_delta as RDL
from .canon import Canon


@dataclass(frozen=True)
class Rule:
    id: str
    verb: str
    doc: str
    #: (item, target, cfg) -> does the rule's condition hold NOW
    when: Callable[[Any, str, Config], bool]
    #: A rule that also reads the folded state, the canonical command and the agent's
    #: reason: (state, item, canon, cfg, reason) -> "" when every condition holds, else why not.
    verify: Callable[[Any, Any, Canon, Config, str], str] | None = None
    #: Every use notifies the operator (`approvals log`, `doctor`), not only the record.
    notify: bool = False
    #: A rule that also reads FACTS the caller computed before asking (the pins snapshot rule:
    #: the diff the regeneration would write): (item, canon, cfg, reason, facts) -> "" when
    #: every condition holds, else why not. Without facts such a rule steps aside.
    verify_facts: Callable[[Any, Canon, Config, str, dict | None], str] | None = None


def _claim_unavailable(it, target: str, cfg: Config) -> bool:
    """`claim_unavailable`: the item is HELD by a lease that has LAPSED -- its holder gone
    (vanished/unavailable, a crashed or dead lane) -- which is exactly the takeover a
    `claim.force` over it performs. The rule is documented for that recovery, never for a
    plain claim the scheduler just refused for its dependencies: a dep-blocked item with NO
    holder, and a LIVE holder, are not "a vanished holder", so the rule must not answer them.
    Its old `_true` predicate answered ANY `claim.force` once the standing window was open, so
    a plain agent claim of a dep-unmet item (refused by `plan_blocker`, re-run as
    `claim.force`) was silently force-granted over its unmet dependencies
    (B-claim-unavailable-fires-past-deps). Requiring a lapsed lease is what stops that: no
    lease -> no answer, a live holder -> no answer."""
    lease = it.lease
    return lease is not None and not lease.live(clock.now_utc().timestamp(), cfg.lease.grace_s)


def _unavailable_enough(it, gate: str, cfg: Config) -> bool:
    runs = [r for r in it.runs_of(gate) if r.outcome == "unavailable"]
    return len(runs) >= cfg.approvals.policy_unavailable_runs


def _measured_baseline_red(it, gate: str, cfg: Config) -> bool:
    """`accept_baseline_red`: ``gate`` is a partial ddflow MEASURED baseline-red, and NOT one only
    a person accepts. A measured partial `gate run` did not auto-accept (its failing tests sit in
    a file the item changed or reaches, or the knob is off; `GA.person_only`) is a person's call
    (`gate_accept.next_step`, D-baseline-red-auto-accept), so the standing rule steps aside for it
    through the SAME helper `complete_unavailable` reads (B7657fc26be)."""
    return not GA.refusal(it, gate) and not GA.person_only(it, gate, cfg)


#: The required-gate outcomes a ROUTINE completion may finish over without a person: the ONE
#: enumeration (`core.records.gates.COVERAGE_GAP_OUTCOMES`) the predicate and the completion
#: coverage-gap set both read, never a list spelled here (Bb67dc543b6).
_COVERAGE_GAP_OUTCOMES = COVERAGE_GAP_OUTCOMES


def _unavailable_unmet_only(it, target: str, cfg: Config) -> bool:
    """`complete_unavailable`: `target` -- the FULL `Verdict.unmet_gates` list the
    completion site (`_auto_complete_unavailable`) passes, never a caller-derived subset --
    must be non-empty, and every gate it names a REQUIRED gate recorded `unavailable`
    (a tool could not run), `partial` (it reported partway), or `skipped` (the agent set
    it aside with a recorded reason) -- `_COVERAGE_GAP_OUTCOMES`. A required gate recorded
    `failed` ALWAYS blocks, whatever `target` names (the OVER-FIRE guard below), and a
    never-run (silent) required gate blocks the same way -- its empty outcome is in no
    coverage-gap set, so the outcome check refuses it. An excused required
    gate (`applies_when` not_applicable, a chore's skip, a person-accepted partial) is
    already NOT in `Verdict.unmet_gates`, so it is not in `target` and is not re-judged:
    the verdict alone knows what `applies_when` excused. A `partial` that only a person
    accepts (`GA.person_only`, a measured baseline-red partial `gate run` did not
    auto-accept) is refused here too, so the rule's own predicate and the completion site
    read the SAME helper and cannot drift (B-complete-self-approves-over-person-only-partial)."""
    required = set(required_gates(cfg))
    for g in required:
        if it.gate_outcome(g) == GateOutcome.FAILED.value:
            return False
        # A `skipped` that masked a FAILED run (DX-skip-failed-gate) is a failure wearing a
        # gap's outcome: only the record path that produces it for a required gate is refused
        # today, so this is defense-in-depth, not a reachable state (Bb67dc543b6, roborev).
        if it.gate_outcome(g) == GateOutcome.SKIPPED.value and skipped_after_failure(it, g):
            return False
    names = [g for g in (target or "").split(",") if g]
    return bool(names) and all(
        g in required
        and not it.gate_satisfied(g, True)
        and it.gate_outcome(g) in _COVERAGE_GAP_OUTCOMES
        and not GA.person_only(it, g, cfg)
        for g in names
    )


#: The round-cap skip rule (D-skip-at-round-cap-default): on in the packaged defaults.
ROUND_CAP_RULE_ID = "skip_exhausted_rounds_triaged"


def _at_round_cap(it, gate: str, cfg: Config) -> bool:
    """`skip_exhausted_rounds_triaged`'s cheap precondition: the gate's review budget is
    exactly spent (rounds used == a positive [review].max_rounds). The rest is `verify`."""
    cap = cfg.review.max_rounds
    return cap > 0 and RD.rounds_used(it, gate) == cap


def _exhausted_and_triaged(state, it, canon: Canon, cfg: Config, reason: str) -> str:
    """Everything else the rule needs, verified from the records (`review_debt`): a plain
    skip with a reason, 0 untriaged, every confirmed finding fixed or filed, no HIGH or
    critical one left unfixed."""
    return RD.exhausted_rounds_problem(state, cfg, it, canon.target, canon.args, reason)


#: The verb of the pins rule. Its canon names the RECIPE in `item` (`--only <recipe>`), not a work
#: item, so the rule resolves the work item itself (`_acting_item`) and `when` reads the recipe.
PINS_VERB = "pins.regenerate"
PINS_RULE_ID = "pins_regenerate"


def _generated_recipe(it, recipe: str, cfg: Config) -> bool:
    """`pins_regenerate` (the door, `api.pin_files._recipe_untouched`, owns that the recipe is
    unedited in the agent's tree): ``recipe`` is on the operator's allowlist
    (`[approvals].policy_pin_recipes`), is defined in the TRUSTED checkout's recipes file
    (`cfg.root`, the primary), and every file it owns lies inside `[lease].shared_globs`: a recipe
    that rewrites a file the project does not call generated is a person's call."""
    if not recipe or recipe not in cfg.approvals.policy_pin_recipes or cfg.root is None:
        return False
    try:
        found = {r.name: r for r in PN.load_recipes(cfg.root, cfg)}
    except ValueError:  # recipes that do not parse: nothing is trusted
        return False
    r = found.get(recipe)
    shared = list(cfg.lease.shared_globs)
    return r is not None and bool(r.files) and all(is_shared(f, shared) for f in r.files)


PINS_SNAPSHOT_RULE_ID = "pins_snapshot"


def _behavioural_recipe(it, recipe: str, cfg: Config) -> bool:
    """`pins_snapshot`: ``recipe`` is a pin that records expected BEHAVIOUR (not derived: a
    derived pin needs no approval at all)."""
    return bool(recipe) and not PD.is_derived(recipe, cfg.pins.derived, cfg.pins.behavioural)


def _snapshot_facts(it, canon: Canon, cfg: Config, reason: str, facts: dict | None) -> str:
    """Why the snapshot rule does not answer ("" when it does): a SMALL mechanical re-record,
    inside the files the acting item's own change covers, with the agent's reason. ``facts`` is
    what the door computed from the preview diff: ``{"changed_lines": n, "files": [...]}``."""
    if facts is None:
        return "no diff could be computed"
    if cfg.pins.snapshot_require_reason and not reason.strip():
        return "the agent gave no --why"
    if facts["changed_lines"] > cfg.pins.snapshot_max_lines:
        return f"{facts['changed_lines']} changed lines is over [pins].snapshot_max_lines"
    if cfg.pins.snapshot_in_globs:
        own = [*it.globs, *cfg.pins.snapshot_extra_globs]
        out = [f for f in facts["files"] if not any(inside(f, g) for g in own)]
        if out:
            return f"{out[0]} is outside the item's own globs"
    return ""


#: The rule for one more delta round. Its conditions are in `review_delta`, bound when they are asked:
#: that module reads the gates, which import this one.
REVIEW_DELTA_RULE_ID = "review_delta_triaged"
REVIEW_VERB = "review.force"


def _rounds_spent(it, gate: str, cfg: Config) -> bool:
    return RDL.budget_spent(it, gate, cfg)


def _review_record(state, it, canon: Canon, cfg: Config, reason: str) -> str:
    return RDL.record_problem(state, it, canon, cfg, reason)


def _review_round(it, canon: Canon, cfg: Config, reason: str, facts: dict | None) -> str:
    return RDL.round_problem(it, canon, cfg, reason, facts)


def _acting_item(state, canon: Canon, cfg: Config):
    """The ONE work item the acting agent holds a live lease on (None for none or several):
    the item whose use of a pins rule is counted. A rule answers an agent that is working an item,
    never an identity that merely names one."""
    now = clock.now_utc().timestamp()
    held = [
        i
        for i in state.items.values()
        if i.lease is not None
        and i.lease.holder == canon.agent
        and i.lease.live(now, cfg.lease.grace_s)
    ]
    return held[0] if len(held) == 1 else None


RULES: dict[str, Rule] = {
    r.id: r
    for r in (
        Rule(
            "skip_after_unavailable",
            "gate.skip.failed_review",
            "skip a failed review gate whose reviewer was recorded unavailable several times",
            _unavailable_enough,
        ),
        Rule(
            ROUND_CAP_RULE_ID,
            "gate.skip.failed_review",
            "skip a failed review gate whose review rounds are exactly spent, every finding "
            "triaged and every confirmed one fixed or filed (none HIGH left unfixed); notifies",
            _at_round_cap,
            verify=_exhausted_and_triaged,
            notify=True,
        ),
        Rule(
            "accept_baseline_red",
            "approve.partial",
            "accept a partial that ddflow measured baseline-red",
            _measured_baseline_red,
        ),
        Rule(
            "complete_unavailable",
            "complete.force",
            "complete an item whose unmet completion condition is an unavailable tool/gate, "
            "inside the standing window",
            _unavailable_unmet_only,
        ),
        Rule(
            "claim_unavailable",
            "claim.force",
            "claim an item held by a vanished/unavailable holder, inside the standing window",
            _claim_unavailable,
        ),
        Rule(
            PINS_SNAPSHOT_RULE_ID,
            PINS_VERB,
            "re-record ONE behavioural pin recipe when the preview diff is small, inside the "
            "acting item's own globs, and the agent gave its reason, inside the standing window",
            _behavioural_recipe,
            verify_facts=_snapshot_facts,
        ),
        Rule(
            PINS_RULE_ID,
            PINS_VERB,
            "regenerate one generated pin recipe on the operator's allowlist, once per recipe "
            "and work item, inside the standing window",
            _generated_recipe,
        ),
        Rule(
            REVIEW_DELTA_RULE_ID,
            REVIEW_VERB,
            "run one more DELTA review round of a gate whose rounds are used up, when every finding "
            "has a verdict and a later commit changed the file of each confirmed one, inside the "
            "standing window; never a pass; notifies",
            _rounds_spent,
            verify=_review_record,
            verify_facts=_review_round,
            notify=True,
        ),
    )
}

#: The channel of a chat answer as `via` records it (`harness.VIA`; that module imports this one).
CHAT = "harness"


def _as_of(row: dict[str, Any], at: float) -> dict[str, Any]:
    """``row`` as it stood ``at``: a revocation that came later had not happened yet, and what the
    window gave until then stays given."""
    if clock.epoch(row.get("revoked_at") or "", default=0.0) <= at:
        return row
    return {**row, "state": ANSWERED, "revoked_at": "", "revoked_by": ""}


def _revoked_choice(row: dict[str, Any]) -> bool:
    """A window choice taken back. No proof is asked: it can only close."""
    return bool(row["opened_window"] and row.get("revoked_at"))


def _says_window(row: dict[str, Any]) -> bool:
    """Whether ``row`` says that the operator chose the standing window: an approval that stands,
    given in chat. Only that channel offers the choice and proves it (`harness.verify` compares
    the option itself); a terminal's or a signed answer proves its outcome, not this claim."""
    return (
        bool(row["opened_window"] and row["answered_at"])
        and (row["type"], row["state"], row["outcome"]) == (APPROVAL, ANSWERED, APPROVED)
        and row["via"] == CHAT
    )


def window_start(state, cfg: Config, *, at: float = math.inf) -> float:
    """When the operator last opened the standing window (by ``at``): the epoch of the newest answer that
    picked the standing-window choice, 0.0 when there is none. Only that proven choice opens it
    (operator, Q2bc417a97d): an automatic approval neither opens nor extends it, so the window ends
    `[approvals].standing_window_s` after the choice however much it is used (Be779453216), and a
    record of an automatic approval, which carries no proof, is worth nothing here
    (B74e98af992), nor is a claimed choice whose proof does not hold (B490cd320a8). Which verbs the open window covers is `[approvals].standing_verbs`,
    whatever verb the choice was made on. Revoking the newest choice closes the window: an earlier
    choice does not come back into force.
    The fold keeps every ask row for the life of the log, so the start outlives the answer's TTL."""
    chosen = [
        (clock.epoch(r["answered_at"], default=0.0), r)
        for r in (_as_of(row, at) for row in asks_of(state).values())
        if _says_window(r) or _revoked_choice(r)
    ]
    # newest first, so only the choices that could count have their proof read
    newest = sorted((c for c in chosen if c[0] <= at), key=lambda c: c[0], reverse=True)
    for when, row in newest:
        if _revoked_choice(row):
            return 0.0
        if not Q.unproven(row, cfg):
            return when
    return 0.0


def window_until(state, cfg: Config) -> float:
    """When the window the operator last opened ends, 0.0 when none was ever opened."""
    start = window_start(state, cfg)
    return start + cfg.approvals.standing_window_s if start > 0.0 else 0.0


def window_line(state, cfg: Config, now: float) -> str:
    """The open window in one line for doctor, `approvals log` and the brief: when it ends and how
    many automatic approvals it gave; "" when it is closed or no rule is switched on."""
    until = window_until(state, cfg)
    if not cfg.approvals.policy or now >= until:
        return ""
    since = until - cfg.approvals.standing_window_s
    # the rules that need the window: neither the retry rule nor ddflow's own acceptances
    windowed = {f"policy:{rule}" for rule in RULES}
    given = sum(
        1
        for r in asks_of(state).values()
        if r["policy"]
        and r["answered_by"] in windowed
        and clock.epoch(r["answered_at"], default=0.0) >= since
    )
    return (
        f"standing approval window: open until {clock.iso_at(until, timespec='seconds')}, "
        f"{given} automatic approval(s) since the operator opened it"
    )


def _window_open(canon: Canon, state, cfg: Config, now: float) -> bool:
    """Is the standing window open now, for ``canon``'s verb? The verb must be inside
    `[approvals].standing_verbs` and the operator must have opened the window less than
    `[approvals].standing_window_s` seconds ago."""
    return canon.verb in cfg.approvals.standing_verbs and now < window_until(state, cfg)
