"""What `merge` does about gates that are not settled (DX-merge-force-flag).

A check of the item's pipeline (`[merge].checks`: ci, unit_tests) that failed, could not run
or never ran refuses the merge (D-merge-refuses-unrun-checks) unless a person approves it. A FAILED
ci never gets here: `[gates].merge_blocked_by_failed` refuses it, and nothing overrides that.

`[merge].require_gates`: `warn` lands the branch and names the unmet gates (D-scope-focus-2026-11);
`refuse` needs `--force`: a person's alone, an agent's with an operator approval bound to the exact
unmet gates and spent only when nothing else refuses the merge. Also the real state of every gate,
for the merge record (Bb55340e14b: the post-merge check's `passed` read as the ci gate's)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.digest import content_digest
from . import approval as AP
from . import completion as CM
from . import gate_accept as GA
from . import gates as G
from . import logblobs as LB
from .approvals import consume as CN
from .approvals.canon import Canon

VERB = "merge.force"
#: The merge gate is the one this very merge records, so it is never "unmet" by the merge.
_SELF = "merge"
#: said when the gate run recorded no reason of its own (a measurement made before the automatic acceptance)
NO_REASON = (
    "the gate run recorded no reason: check [gates].baseline_red_auto, or re-run the gate "
    "(the measurement may predate the automatic acceptance)"
)


@dataclass
class Assessment:
    """The gates a merge would leave unsettled, and the mode that decides what that means."""

    mode: str = "warn"
    #: gate -> its recorded outcome (or "not run"), only the unmet required ones
    unmet: dict[str, str] = field(default_factory=dict)
    #: gate -> recorded outcome, the unmet required gates that are a MEASURED baseline-red
    #: partial only a person accepts (`gate_accept.person_only`). `complete` refuses these on
    #: a landed item whose tree is gone, so `warn` mode may not land them either (B0eca409559).
    person_only: dict[str, str] = field(default_factory=dict)
    #: gate -> its state, every check the pipeline still owes, `[gates].required` or not, so the
    #: warning names ci too
    checks: dict[str, str] = field(default_factory=dict)
    #: gate -> why, the checks that refuse the merge (`gates.checks_without_result`)
    blocking: dict[str, str] = field(default_factory=dict)
    #: the blocking checks with no command, which nothing can run until one is set
    no_command: list[str] = field(default_factory=list)
    #: gate -> why ddflow did not accept that person-only partial itself (`baseline.auto.why`)
    why: dict[str, str] = field(default_factory=dict)
    #: gate -> recorded outcome ("" when never run), every gate that has a record or is required
    states: dict[str, str] = field(default_factory=dict)

    @property
    def refuses(self) -> bool:
        return bool(self.person_only or self.blocking) or (
            self.mode == "refuse" and bool(self.unmet)
        )

    @property
    def open(self) -> dict[str, str]:
        """Every gate this merge leaves unsettled: the required ones, the checks, the blocking."""
        return {**self.unmet, **self.checks, **self.blocking}

    def awaiting(self) -> list[str]:
        return [f"{g}={o}" for g, o in self.open.items()]


def mode_of(cfg: Any) -> str:
    """`[merge].require_gates`: `warn` lands and names the unmet gates; `refuse` needs
    `--force` (a person's alone, an agent's with an operator approval)."""
    return cfg.merge.require_gates or "warn"


def assess(repo: Path, cfg: Any, st: Any, item: str, rerun: Any = ()) -> Assessment:
    """Which gates of ``item`` are unsettled: the complete verdict's own list, and the checks.
    ``rerun``: the gates the caller just ran on what lands, so their record need not say so."""
    it = st.items[item]
    memo: dict = {}
    v = CM.verdict(st, cfg, item, repo=repo, cache=memo)
    unmet = {g: it.gate_outcome(g) or "not run" for g in v.unmet_gates if g != _SELF}
    person_only = {
        g: it.gate_outcome(g) or "not run"
        for g in v.unmet_gates
        if g != _SELF and (GA.person_only(it, g, cfg) or GA.denied(st, item, g))
    }
    owed = unsettled_checks(st, cfg, item, repo, cfg.merge.checks, cache=memo)
    blocking = G.checks_without_result(it, cfg, owed, rerun)
    defs = G.load_gates(repo, cfg) if blocking else {}
    return Assessment(
        mode=mode_of(cfg),
        unmet=unmet,
        checks={g: it.gate_outcome(g) or "not run" for g in owed if g not in rerun},
        blocking=blocking,
        no_command=[g for g in blocking if not (defs.get(g) and defs[g].is_command_gate)],
        person_only=person_only,
        why=why_not_accepted(it, person_only, cfg),
        states=gate_states(it, [*unmet, *owed]),
    )


def unsettled_checks(
    state: Any,
    cfg: Any,
    item_id: str,
    repo: Path,
    checks: Any,
    *,
    cache: dict | None = None,
) -> list[str]:
    """Which of the gates ``checks`` ``item_id`` still owes, by the rule `CM.verdict` has for a
    required gate: the actual diff picks the pipeline, and a chore's recorded skip, an accepted
    baseline-red partial and a partial the scheduled whole-suite run settles are not owed. A pass
    somebody typed is (D-typed-results-do-not-count), though `complete` takes it."""
    it = state.items[item_id]
    paths = CM.changed_paths(repo, it, cache=cache)
    s = G.status(state, cfg, item_id, G.load_gates(repo, cfg), diff=lambda: paths, repo=repo)
    excused, _chore, _why = CM.CO.judge(state, cfg, it, paths)
    owed = CM._unsettled(cfg, it, excused, s, checks, state)
    mine = [g for g in checks if g in s.pipeline and g not in s.not_applicable]
    typed = [g for g in mine if it.gate_outcome(g) == "passed" and G.typed_by_hand(it.gates[g])]
    return [g for g in checks if g in owed or g in typed]


def why_not_accepted(it: Any, gates: Any, cfg: Any = None) -> dict[str, str]:
    """gate -> the reason the automatic acceptance (D-baseline-red-auto-accept) did not take that
    measured baseline-red partial, from the gate run's own evidence ("" when it recorded none)."""
    out: dict[str, str] = {}
    for g in gates:
        rec = it.gates.get(g)
        base = LB.full((rec.evidence or {}) if rec else {}).get("baseline") or {}
        auto = base.get("auto") or {}
        why = (
            "automatic acceptance superseded because [gates].baseline_red_auto is off"
            if GA.auto_superseded(auto, cfg)
            else auto.get("why")
        )
        out[g] = str(why or NO_REASON)
    return out


def gate_states(it: Any, extra: Any = ()) -> dict[str, str]:
    """Every gate's real recorded outcome; unrecorded required gates read "not run"."""
    states = {g: rec.outcome for g, rec in it.gates.items()}
    for g in extra:
        states.setdefault(g, "not run")
    return states


def warning(item: str, a: Assessment) -> str:
    return (
        f"merged {item} with gates unsettled: {', '.join(a.awaiting())}. The item is "
        f"merged, awaiting gates; settle them (`ddflow gate status {item}`), then "
        f"`ddflow complete {item}`."
    )


def refusal(item: str, a: Assessment, *, by_agent: bool) -> str:
    """The refusal of a merge with no `--force`: names the gates and the next call."""
    if a.person_only:
        names = ", ".join(f"{g}={o}" for g, o in a.person_only.items())
        rest = ", ".join(f"{g}={o}" for g, o in a.unmet.items() if g not in a.person_only)
        more = f" (also unsettled: {rest})" if rest else ""
        reasons = "; ".join(f"{g}: {w}" for g, w in a.why.items() if w)
        more += f". Not accepted automatically because {reasons}" if reasons else ""
        return (
            f"cannot merge {item}: a required gate is a measured baseline-red partial only a "
            f"person accepts, and `complete` would refuse the same partial once {item} is "
            f"landed -- its tree is gone, so re-running the gate would measure nothing: {names}"
            f"{more}. Fix what it names and re-run the gate before merging (a person may still "
            f"`ddflow approve {item} <gate>` to accept it)."
        )
    nxt = (
        f"`ddflow merge {item} --force --approval request` (an agent: the operator answers in chat)"
        if by_agent
        else f"`ddflow merge {item} --force`"
    )
    if a.blocking:
        return _blocked(item, a, nxt)
    return (
        f"cannot merge {item}: [merge].require_gates = refuse and required gates are unsettled: "
        f"{', '.join(a.awaiting())}. Settle them (`ddflow gate status {item}`) or override with {nxt}."
    )


def _blocked(item: str, a: Assessment, override: str) -> str:
    """The refusal over a check that failed or gave no result, with the command to run for each."""
    said = ", ".join(f"{g} {o}" for g, o in a.blocking.items())
    able = [g for g in a.blocking if g not in a.no_command]
    run = "Run " + ", ".join(f"`ddflow gate run {item} {g}`" for g in able) if able else ""
    ways = [f"{run}, fix what fails, then merge."] if able else []
    ways += [
        f"{g} has no command, so nothing can run it: set `[gate.{g}].command`, or a person takes "
        f"{g} out of [merge].checks, or ask for an approval."
        for g in a.no_command
    ]
    rest = ", ".join(f"{g}={o}" for g, o in a.unmet.items() if g not in a.blocking)
    also = f" [merge].require_gates = refuse holds it too: {rest}." if rest else ""
    return (
        f"cannot merge {item}: {said}. Landing it can turn the base red. {' '.join(ways)} If a "
        f"check cannot run, override with {override}; a result recorded by hand is not one, "
        f"whoever records it.{also if a.mode == 'refuse' else ''} ([merge].checks names the checks; "
        f"an empty list turns this off.)"
    )


def canon_of(log: Any, item: str, a: Assessment) -> Canon:
    """The command an approval is of: this agent, this item, exactly these unmet gates."""
    return Canon(
        verb=VERB,
        agent=log.agent_id,
        item=item,
        target=",".join(sorted(a.open)),
        state=content_digest("\n".join(sorted(f"{g}={o}" for g, o in a.open.items()))),
    )


def authorise(
    log: Any, cfg: Any, item: str, a: Assessment, *, force: bool, approval: str, agent: str
) -> tuple[dict[str, Any] | None, str, str]:
    """(proof, refusal, pending): the override's authority WITHOUT spending an agent's approval.
    ``pending`` names an approval id the caller must spend AFTER its landing landed -- only for
    the real ``--approval <id>`` case; it is "" for a person's `--force` (`{"by": "person"}`)
    and for a standing-policy answer, which `operator_gate` already recorded (B527b0a518c)."""
    if not a.refuses:
        return None, "", ""  # nothing is unsettled, or the mode only warns: no override is needed
    by_agent = bool(AP.agent_marker(agent))
    if not force:
        return None, refusal(item, a, by_agent=by_agent), ""
    if not by_agent:
        return {"by": "person"}, "", ""
    if approval and approval != CN.REQUEST:
        # a real approval id: VALIDATE without spending; [`spend`] records the use only after
        # the caller's landing landed, so a landing that fails leaves it unspent (B527b0a518c).
        d = CN.check(log, canon_of(log, item, a), approval, cfg=cfg)
        return (d.stamp, "", approval) if d.ok else (None, d.message, "")
    # no id, or `--approval request`: file the request / a standing policy answers (never a spend).
    d = CN.operator_gate(log, cfg, canon_of(log, item, a), approval_id=approval, auto=False)
    return (d.stamp, "", "") if d.ok else (None, d.message, "")


def spend(log: Any, cfg: Any, item: str, a: Assessment, approval: str) -> CN.Decision:
    """Record one use of the agent's validated ``approval`` ([`authorise`]), after the landing
    landed (B527b0a518c). Returns CN's `Decision`, not just the stamp: the caller checks
    ``.ok`` -- a spend that fails here means another consumer took the single use (or it
    expired) between [`authorise`]'s check and this spend, and the landing must not record a
    bogus proof."""
    return CN.spend(log, canon_of(log, item, a), approval, cfg=cfg)
