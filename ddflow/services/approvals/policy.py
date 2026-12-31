"""Standing approval rules (RA-policy, D-RA-4, D-RA-Q8): an operator who switched a rule on has
decided in advance, within a cap, and every use is on the record.

Rules are registered HERE, in code, each for ONE verb with a named predicate over facts ddflow
computes: a rule can never name an arbitrary command. They ship OFF, except
`skip_exhausted_rounds_triaged` (D-skip-at-round-cap-default), which the packaged defaults switch
on: it answers only what ddflow verified itself, and an explicit project setting wins.
A use is recorded as a request answered by `policy:<id>` (never a person) and spent at once
(`engine.record_policy`), so `approvals log` and `doctor` show it; past `policy_max_uses` for the
same item and target the rule steps aside and a person is asked as before.

The RETRY-THRESHOLD rule (`[approvals].auto_approve_after_retries`, id `auto-after-retries`) is the
one standing rule NOT in `RULES`: it spans the generic T2 verbs (`RETRY_VERBS`), is gated on the
answered+refused COUNT (never the window, never `policy_max_uses`) and always notifies the
operator on every use (`refusals` -> `_approved` with `notify`)."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ...config import Config
from ...core import clock
from ...core.admission import is_shared
from ...core.globs import inside
from ...core.handlers.asks import ANSWERED, APPROVAL, APPROVED, EXPIRED, PENDING, asks_of
from ...core.records.gates import COVERAGE_GAP_OUTCOMES, GateOutcome
from .. import gate_accept as GA
from .. import pins as PN
from .. import pins_derived as PD
from ..ask import engine as E
from ..away import window as AW
from ..gates import review_debt as RD
from ..gates.defs import required_gates
from ..gates.failed_gate import skipped_after_failure
from . import question as Q
from . import request as R
from . import review_delta as RDL
from . import sites
from .canon import Canon

#: The retry-threshold standing rule: recorded as `policy:auto-after-retries`. Not a `RULES`
#: entry (that table is one verb each, window-gated); this one spans the generic T2 class and is
#: gated on the answered+refused COUNT (`[approvals].auto_approve_after_retries`), never the window.
RETRY_RULE_ID = "auto-after-retries"
RETRY_VERBS = ("complete.force", "claim.force", "gate.skip.failed_review", "approve.partial")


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


#: The channel of a chat answer as `via` records it (`harness.VIA`; that module imports this one).
CHAT = "harness"
_WORK_ITEM_PREFIX = "  work item: "


def _facts_line(facts: dict) -> str:
    files = ", ".join(facts.get("files", [])[:5])
    return f"\n  diff: {facts.get('changed_lines', 0)} changed line(s) in {files or '-'}"


def _work_item_line(item_id: str) -> str:
    return f"\n{_WORK_ITEM_PREFIX}{item_id}"


def _work_item_of(text: str) -> str:
    """The work item an answer's text records ("" when it records none)."""
    for line in text.splitlines():
        if line.startswith(_WORK_ITEM_PREFIX):
            return line[len(_WORK_ITEM_PREFIX) :].strip()
    return ""


def _another_item(state, work_item: str, text: str) -> bool:
    named = _work_item_of(text)
    return bool(named) and named != work_item and named in state.items


def used(state, rule_id: str, subject: str, work_item: str = "", *, since: float = 0.0) -> int:
    """How many times ``rule_id`` already approved this subject (item and target); with
    ``work_item`` only the uses recorded for that work item (the pins rule, whose subject is the
    recipe alone). A use is SPENT once its effect landed: a policy answer recorded without its
    spend (`record_policy(consume=False)`, the pins rule: its recipe may refuse to record) does
    not count here, so a refused or failed recipe leaves the use available (Bebbcb8261c). Fails
    CLOSED: a use is left out of the count only when its text names ANOTHER work item that
    exists; a text that names none, or something that is no item, counts against this one, so a
    drifted text can only make the cap tighter, never unbounded. ``since``: only uses from then on."""
    return sum(
        1
        for r in asks_of(state).values()
        if r["policy"]
        and r["answered_by"] == f"policy:{rule_id}"
        and r["subject"] == subject
        and r["used"] > 0
        and clock.epoch(r["answered_at"], default=since) >= since
        and (not work_item or not _another_item(state, work_item, r["text"]))
    )


def refusals(state, canon: Canon) -> int:
    """How many times ``canon``'s verb was filed for its item and left unanswered (the operator
    was asked and did not answer): every ask of that verb for that item whose state is still
    `pending` (or `expired`), counted regardless of which agent asked. A withdrawn or answered
    ask is not a refusal: the asker took it back, or the operator DID answer."""
    item = canon.item
    n = 0
    for r in asks_of(state).values():
        if r["verb"] != canon.verb or r["state"] not in (PENDING, EXPIRED):
            continue
        try:
            asked_item = json.loads(r["canon"]).get("item")
        except (json.JSONDecodeError, TypeError, AttributeError):
            continue
        if asked_item == item:
            n += 1
    return n


def retry_armed(cfg: Config, canon: Canon) -> bool:
    """Is the retry-threshold rule armed for ``canon``: `[approvals].auto_approve_after_retries`
    above 0 and ``canon.verb`` a generic T2 retry verb. While armed, the refusal site's re-file of
    an unresolved retry verb must be a NEW filing, not the deduplicated pending one, so
    `refusals` accumulates over distinct filings and the threshold becomes reachable."""
    return cfg.approvals.auto_approve_after_retries > 0 and canon.verb in RETRY_VERBS


def _approved(
    log,
    cfg: Config,
    canon: Canon,
    reason: str,
    rule_id: str,
    *,
    notify: int = 0,
    work_item: str = "",
    consume: bool = True,
    facts: dict | None = None,
) -> dict[str, Any]:
    """Record a standing-rule answer of ``canon`` (reused by the window rules and the retry rule):
    the request, its `policy:<id>` answer and its single spend, with the stamp the effect event
    writes. ``consume`` False answers without the spend and flags the stamp ``deferred``: the pins
    rule spends its use only once the recipe has actually re-recorded (Bebbcb8261c). ``notify``
    nonzero flags an operator notification on the answer (the retry rule)."""
    ask_id = E.record_policy(
        log,
        cfg,
        subject=canon.subject(),
        digest=canon.digest(),
        text=R.render(canon, reason, cfg.approvals.reason_chars)
        + (_work_item_line(work_item) if work_item else "")
        + (_facts_line(facts) if facts else "")
        + f"\n  approved by standing rule: {rule_id}",
        command=R.command_of(canon, cfg, agent_reason=reason),
        rule_id=rule_id,
        agent=canon.agent,
        notify=notify,
        consume=consume,
    )
    stamp: dict[str, Any] = {
        "ask": ask_id,
        "approved_by": f"policy:{rule_id}",
        "via": "policy",
        "level": 1,
        "digest": canon.digest(),
        "proxy": canon.agent,
        "policy": rule_id,
    }
    if not consume:
        stamp["deferred"] = True
    return stamp


def person_only_target(it, verb: str, target: str, cfg: Config | None = None) -> bool:
    """Does ``verb`` over ``target`` name a measured baseline-red partial only a person accepts
    (`GA.person_only`)? `approve.partial` targets one gate, `complete.force` the comma-joined
    unmet gates; no other verb accepts a partial. The retry-threshold rule, which answers the
    generic T2 verbs without a per-rule predicate, steps aside for it (B1bc4733e43)."""
    if verb not in ("approve.partial", "complete.force"):
        return False
    return any(GA.person_only(it, g, cfg) for g in (target or "").split(",") if g and g in it.gates)


def _answering(canon: Canon, state, cfg: Config, work: str, now: float) -> list[str]:
    """The rules for ``canon``'s verb that a window arms now and that are not used up: `policy`'s in the
    standing window, and an away window's own (`services/away`), each with its limit."""
    on = [r for r in cfg.approvals.policy if r in RULES and RULES[r].verb == canon.verb]
    if on and not _window_open(canon, state, cfg, now):
        on = []
    most = cfg.approvals.policy_max_uses
    left = [r for r in on if used(state, r, canon.subject(), work) < most]
    away, since = AW.armed(state, cfg, canon.verb, now)
    left += [
        r
        for r, cap in away.items()
        if r not in left and used(state, r, canon.subject(), work, since=since) < cap
    ]
    return left


def _rule_stamp(
    log,
    cfg: Config,
    state,
    canon: Canon,
    it,
    work: str,
    reason: str,
    now: float,
    consume: bool = True,
    facts: dict | None = None,
) -> dict[str, Any] | None:
    """The stamp of the first enabled `RULES` entry that approves ``canon`` now (``work`` is the
    pins rule's work item: its canon names a recipe, not an item), or None. ``consume`` False
    answers the pins rule without its spend (Bebbcb8261c): the recipe re-records later."""
    # a policy answer is a standing decision: never above L1, never a tier-3 act
    if canon.site.min_level > 1 or canon.site.tier == sites.T3:
        return None
    target = canon.item if work else canon.target
    for rule_id in _answering(canon, state, cfg, work, now):
        rule = RULES[rule_id]
        if not rule.when(it, target, cfg):
            continue
        if rule.verify is not None and rule.verify(state, it, canon, cfg, reason):
            continue
        if rule.verify_facts is not None and rule.verify_facts(it, canon, cfg, reason, facts):
            continue
        return _approved(
            log,
            cfg,
            canon,
            reason,
            rule_id,
            notify=1 if rule.notify else 0,
            work_item=work,
            consume=consume,
            facts=facts,
        )
    return None


def pins_identity_note(state, cfg: Config, canon: Canon) -> str:
    """Why the standing pins rule did not answer, when the identity presenting the command is
    the reason (bug B52859d5e96): the rule answers the holder of exactly one live lease
    (`_acting_item`), so under an identity holding none, or several, it silently stepped aside
    and a request for a person was filed. "" when the rule is off, the verb is another, or
    the identity does hold exactly one lease."""
    if canon.verb != PINS_VERB or not (
        PINS_RULE_ID in cfg.approvals.policy or AW.switched_on(state, cfg, PINS_RULE_ID)
    ):
        return ""
    if _acting_item(state, canon, cfg) is not None:
        return ""
    return (
        f" The standing pins rule answers only the agent holding exactly one live lease, and "
        f"{canon.agent} does not: run as the lease holder (`export DDFLOW_AGENT=<the agent "
        "holding your item's lease>`, or `ddflow identify`; `ddflow lanes` shows who holds what) "
        "and re-run, or have the operator answer this request."
    )


def apply(
    log,
    cfg: Config,
    state,
    canon: Canon,
    *,
    reason: str = "",
    now: float | None = None,
    consume: bool = True,
    facts: dict | None = None,
) -> dict[str, Any] | None:
    """The stamp of an enabled rule that approves ``canon`` now, or None (ask a person)."""
    pins = canon.verb == PINS_VERB  # its canon names a recipe, not an item (see `PINS_VERB`)
    it = _acting_item(state, canon, cfg) if pins else state.items.get(canon.item)
    if it is None:
        return None
    now = clock.now_utc().timestamp() if now is None else now
    if stamp := _rule_stamp(
        log, cfg, state, canon, it, it.id if pins else "", reason, now, consume, facts
    ):
        return stamp
    if pins:  # only its own rule answers a regeneration: never the retry threshold
        return None
    if canon.site.min_level <= 1:  # the retry rule, like every policy answer, never above L1
        threshold = cfg.approvals.auto_approve_after_retries
        if retry_armed(cfg, canon) and not person_only_target(it, canon.verb, canon.target, cfg):
            n = refusals(state, canon)
            if n >= threshold:
                # COUNT-based, never window-gated, always notifies: record and tell the operator.
                return _approved(log, cfg, canon, reason, RETRY_RULE_ID, notify=n)
    return None


def record_auto(log, cfg: Config, canon: Canon, text: str, rule_id: str) -> str:
    """Record, in the approvals log, an acceptance ddflow made itself under ``rule_id`` (the
    automatic baseline-red acceptance): answered by `policy:<rule>`, notifying the operator
    in `approvals log` and `doctor`. Returns the ask id."""
    return E.record_policy(
        log,
        cfg,
        subject=canon.subject(),
        digest=canon.digest(),
        text=R.render(canon, text, cfg.approvals.reason_chars)
        + f"\n  accepted automatically: {rule_id}",
        command=R.command_of(canon, cfg, agent_reason=text),
        rule_id=rule_id,
        agent=canon.agent,
        notify=1,
    )


def consume_policy(log, ask_id: str, *, agent: str, verb: str, digest: str) -> None:
    """Spend a pins-regenerate answer that was recorded WITHOUT its spend (the stamp returned
    by `_approved(consume=False)` is ``deferred``): the recipe it approved has now actually
    re-recorded, so the single use is spent here, and a recipe that refused or failed left it
    unspent for the retry (Bebbcb8261c)."""
    E.consume_policy(log, ask_id, agent=agent, verb=verb, digest=digest)
