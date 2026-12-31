"""A person accepts one recorded `partial` outcome of a required gate (Bb999d5e20f).

A required gate recorded `partial` (a baseline-red unit_tests, a `partial_exits` command)
blocks `complete`, and until now the only way past was `--force`, which overrides every
blocker and which agents cannot use: so an item whose honest result was partial ended
merged but not completed, and the pressure was to over-record `passed`.

The legitimate paths are two. Re-run the missing part: the new outcome replaces the old.
Or a PERSON runs `ddflow approve <id> <gate>`: an approval (`services.approval`, refused
under an agent identity) of THAT recorded outcome, by digest. Three properties keep it from
becoming a way to turn partial into passed:

* the gate stays `partial` in the record and in `gate status`; completion only stops
  counting it as a blocker, and says so (a warning, and `verify` notes it);
* the digest covers the outcome, its time and its reason, so a re-run or a re-record is a
  different outcome and needs its own acceptance;
* only a `partial` that ddflow MEASURED as baseline-red can be accepted (operator decision
  D-accept-baseline-red-partial): the failing tests also fail on the base branch
  (`services.gates.baseline_red`, evidence `baseline` -> `red` (ev['baseline']['red']), written only by `gate run`: the
  caller's `gate record` cannot set it). Since D-baseline-red-auto-accept `gate run` also decides, from the
  same measurement, whether NO person is needed (`baseline.auto`, `auto_ids`). `failed`, `unavailable` and a hand-recorded or
  `partial_exits` partial are not this path.
"""

from __future__ import annotations

from ..core.digest import content_digest
from ..core.handlers.asks import denial
from ..core.model import Item, State, fold
from . import approval as AP
from . import logblobs as LB
from .approvals import consume as CN
from .approvals.canon import Canon
from .gates import baseline_red as BR
from .gates.defs import required_gates

ACCEPTABLE = "partial"


def subject(item: str, gate: str) -> str:
    return f"gate-accept:{item}:{gate}"


def digest(it: Item, gate: str) -> str:
    """What a person accepts: this item's current record of ``gate``."""
    rec = it.gates.get(gate)
    if rec is None:
        return ""
    return content_digest("\n".join([it.id, gate, rec.outcome, rec.at, rec.reason]))


def refusal(it: Item, gate: str) -> str:
    """Why ``gate`` of ``it`` cannot be accepted ("" when it can)."""
    got = it.gate_outcome(gate)
    if got != ACCEPTABLE:
        return (
            f"{it.id}.{gate} is {got or 'not run'}, not {ACCEPTABLE}: only a partial outcome "
            f"can be accepted by a person. Re-run the gate, or record it honestly"
        )
    base = LB.full(it.gates[gate].evidence or {}).get("baseline")
    if gate not in BR.GATES or not (isinstance(base, dict) and base.get("red") is True):
        return (
            f"{it.id}.{gate} is partial but was not measured baseline-red (the failing tests "
            f"also fail on the base branch): only that partial can be accepted. Re-run the gate"
        )
    return ""


def auto_ids(it: Item, gate: str, cfg=None) -> list[str]:
    """The failing test ids ``gate`` was ACCEPTED AUTOMATICALLY on (D-baseline-red-auto-accept),
    else []: `gate run` measured every one on the base and none in the item's reach, and
    `[gates].baseline_red_auto` is still on. Needs a measured baseline-red partial."""
    if cfg is None or getattr(cfg.gates, "baseline_red_auto", "on") != "on" or refusal(it, gate):
        return []
    auto = (LB.full(it.gates[gate].evidence or {}).get("baseline") or {}).get("auto")
    return (
        list(auto.get("ids") or [])
        if isinstance(auto, dict) and auto.get("accepted") is True
        else []
    )


def auto_superseded(auto: dict, cfg=None) -> bool:
    """Did current config revoke an automatic acceptance the evidence actually recorded?"""
    return (
        auto.get("accepted") is True
        and cfg is not None
        and getattr(getattr(cfg, "gates", None), "baseline_red_auto", "on") != "on"
    )


def _said_no(state: State, item: str, gate: str) -> dict | None:
    canon = Canon(verb="approve.partial", agent="ddflow", item=item, target=gate)
    return denial(state, canon.subject())


def denied(state: State, item: str, gate: str) -> str:
    """The request by which a person said no to accepting ``gate``'s partial, "" when they did
    not: then no automatic acceptance stands, only a later one of their own."""
    said = _said_no(state, item, gate)
    return said["id"] if said else ""


def person_only(it: Item, gate: str, cfg=None) -> bool:
    """Is ``gate`` a measured baseline-red partial that only a person may accept now?

    Historical ``baseline.auto.accepted`` evidence counts only while the current config still
    permits automatic acceptance. Turning ``[gates].baseline_red_auto`` off therefore supersedes
    that evidence instead of letting a standing completion rule silently reuse it
    (B143e8471a4). Callers without a config retain the legacy evidence-only predicate.
    """
    rec = it.gates.get(gate)
    if rec is None:
        return False
    base = LB.full(rec.evidence or {}).get("baseline") or {}
    if base.get("red") is not True:
        return False
    if cfg is not None and getattr(cfg, "gates", None) is not None:
        return not auto_ids(it, gate, cfg)
    return (base.get("auto") or {}).get("accepted") is not True


def accepted(state: State, it: Item, gate: str, cfg=None) -> AP.Verdict:
    """Has the CURRENT partial outcome of ``gate`` been accepted: automatically (``cfg`` given
    and the measurement allows it) or by a person?"""
    if refusal(it, gate):
        return AP.Verdict(False, refusal(it, gate))
    said_no = _said_no(state, it.id, gate)
    if not said_no and (ids := auto_ids(it, gate, cfg)):
        return AP.Verdict(True, f"accepted-baseline-red automatically: {', '.join(ids[:5])}")
    theirs = AP.check(state, subject(it.id, gate), digest(it, gate))
    if not said_no:
        return theirs
    when = said_no.get("revoked_at") or said_no["answered_at"]
    if theirs.ok and theirs.row and theirs.row["at"] > when:
        return theirs
    why = "that approval is older" if theirs.ok else theirs.reason
    return AP.Verdict(False, f"a person denied accepting it ({said_no['id']}): {why}")


def grant(
    log,
    it: Item,
    gate: str,
    *,
    note: str = "",
    requested_agent: str = "",
    proxy: dict | None = None,
) -> AP.Approval:
    """Record the acceptance. Raises `AP.ApprovalRefused` under an agent identity, and
    `ValueError` when the gate's outcome is not a partial."""
    if why := refusal(it, gate):
        raise ValueError(why)
    rec = it.gates[gate]
    return AP.grant(
        log,
        subject(it.id, gate),
        digest(it, gate),
        note=note or f"accepted partial: {rec.reason[:200]}",
        requested_agent=requested_agent,
        proxy=proxy,
    )


def provider(st, item: str, gate: str, args: dict[str, str]) -> str:
    """The state digest of an `approve.partial` request an agent files by hand (`ddflow approvals
    request approve.partial --item I --target G`): the SAME digest `approve` builds. Only a
    measured baseline-red partial can be requested -- never a failed, unavailable, unmeasured
    or review-gate outcome (`refusal`). The verb stays a person's: no policy rule, window or
    retry count answers it for a person-only partial (`policy.person_only_target`)."""
    it = st.items.get(item)
    if it is None:
        raise ValueError(f"no such item {item!r}")
    if gate not in it.gates:
        raise ValueError(f"{item} has no recorded outcome for gate {gate!r}")
    if why := refusal(it, gate):
        raise ValueError(why)
    return digest(it, gate)


def approve(
    log,
    cfg,
    item_id: str,
    gate: str,
    *,
    note: str = "",
    reject: bool = False,
    agent: str = "",
    approval: str = "",
) -> str:
    """`ddflow approve` of a gate that is not a human gate: accept its baseline-red partial.
    Returns the line to print; raises `ValueError` (the CLI prints it) when there is none."""
    it = fold(log.read_all(), strict=False).items.get(item_id)
    if it is None or reject or it.gate_outcome(gate) != ACCEPTABLE:
        raise ValueError(
            f"{gate!r} is not a human-approval gate, so there is nothing for a person "
            f"to approve. Set `[gate.{gate}] human = true` in .ddflow/gates.toml if it "
            f"should be one; otherwise use `ddflow gate record`."
        )
    if gate not in required_gates(cfg):
        raise ValueError(
            f"{gate!r} is not a required gate ([gates].required): a partial outcome of an "
            f"advisory gate blocks nothing, so there is nothing to accept"
        )
    proxy = None
    if why := AP.agent_marker(agent):
        canon = Canon(verb="approve.partial", agent=log.agent_id, item=item_id, target=gate,
                      state=digest(it, gate))  # fmt: skip
        decision = CN.operator_gate(log, cfg, canon, approval_id=approval, reason=note)
        if not decision.ok:
            raise ValueError(
                AP.refusal(why)
                + " "
                + decision.message
                + _after_refusal(it, item_id, gate, cfg, decision, approval)
            )
        proxy = decision.stamp
    try:
        got = grant(log, it, gate, note=note, requested_agent=agent, proxy=proxy)
    except AP.ApprovalRefused as exc:
        raise ValueError(str(exc)) from exc
    return (
        f"{it.id}.{gate} partial outcome ACCEPTED by {got.actor.user}; it stays "
        f"partial on the record, and `complete` no longer counts it as a blocker"
    )


def _after_refusal(it: Item, item_id: str, gate: str, cfg, decision, approval: str) -> str:
    """What follows an agent's refused `approve`. A request this call FILED (``decision.ask_id``
    while no existing id was being spent: `--approval request`, or the auto-filed ask) is never
    followed by "Do NOT request an approval" (B3413fb6a8c): the reply names the filed request,
    then the route that needs no person. A failed spend of a given id gets the usual steering."""
    rerun = f"`ddflow gate run {item_id} {gate}` (MCP ddflow_gate action=run)"
    filed = bool(decision.ask_id) and approval in ("", CN.REQUEST)
    auto = auto_ids(it, gate, cfg)
    if filed:
        why = (
            "`gate run` accepts this baseline-red partial itself"
            if auto
            else "fix what the partial names and re-run it"
        )
        return (
            f" {decision.ask_id} waits for a person. The route that needs none: {why} with {rerun}."
        )
    if auto:
        return (
            f" A baseline-red partial needs no request: `gate run` accepts it itself ({rerun}); "
            "an explicit request is for a person and bypasses the standing rule."
        )
    return next_step(it, item_id, gate, cfg)


def warning(it: Item, gate: str, reason: str, cfg=None) -> str:
    """The warning `complete` prints for a partial that settled on an acceptance."""
    who = (
        "ddflow accepted that baseline-red outcome"
        if auto_ids(it, gate, cfg)
        else "a person accepted that outcome"
    )
    return (
        f"gate {gate} is PARTIAL ({it.gates[gate].reason[:160]}) and settles only because "
        f"{who}: {reason}. It was not passed."
    )


#: The suite gates: a failure of one is a failure of tests, never a coverage gap.
SUITE_GATES = ("ci", "unit_tests")


def _failed_suite_step(it: Item, item_id: str, gate: str) -> str:
    """What to say after a FAILED suite gate (Bc2afdc0431, operator 2026-11-24: failed gates keep
    blocking): the standing `complete_unavailable` rule does not cover it. An item still on its
    branch re-runs the gate; a MERGED one has no worktree to re-run in, so it first needs a
    covering passing whole-suite run: for ci that run records the gate itself, for unit_tests `gate run` then settles through it."""
    head = (
        f"; {gate} FAILED, which the standing complete_unavailable rule does NOT cover (it "
        "answers unavailable, partial and skipped gates only): "
    )
    if getattr(it, "merged_sha", ""):
        run = f"`ddflow ci run --ref {item_id} --full` on a clean tree, or the canary worker"
        if gate == "ci":  # that run records the item's own ci gate directly
            then = "a passing run records the ci gate itself"
        else:
            then = f"then `ddflow gate run {item_id} {gate}` settles through that covering run"
        return (
            head + "the branch is merged, so there is no worktree to re-run in. Get a passing "
            f"whole-suite run of it first ({run}); {then}; otherwise a person decides."
        )
    return head + f"re-run it (`ddflow gate run {item_id} {gate}`) or have a person decide."


def next_step(it: Item, item_id: str, gate: str, cfg=None) -> str:
    """Guide an unsettled baseline-red partial ("" for any other gate).

    Ordinary partials do not seek an approval request (D-baseline-red-auto-accept); when config
    supersedes an earlier automatic acceptance, the agent instead surfaces the person's explicit
    ``approve.partial`` decision (B143e8471a4).
    """
    if it.gate_outcome(gate) == "failed" and gate in SUITE_GATES:
        return _failed_suite_step(it, item_id, gate)
    if it.gate_outcome(gate) != ACCEPTABLE or refusal(it, gate):
        return ""
    auto = (LB.full(it.gates[gate].evidence or {}).get("baseline") or {}).get("auto") or {}
    if auto_superseded(auto, cfg):
        return (
            f"; {gate} is PARTIAL and its earlier automatic acceptance was superseded because "
            "[gates].baseline_red_auto is off. It was not passed and re-running cannot restore "
            f"automatic acceptance while the knob is off. A person must decide this partial: "
            f"`ddflow approve {item_id} {gate}`. An agent must surface that decision with "
            f"`ddflow approvals request approve.partial --item {item_id} --target {gate}`"
        )
    why = auto.get("why") or "[gates].baseline_red_auto is off or the measurement predates it"
    return (
        f"; {gate} is partial and baseline-red but was not accepted automatically ({why}). "
        f"Do NOT request an approval: fix what it names, then re-run it (CLI `ddflow gate run {item_id} {gate}`, "
        f"MCP ddflow_gate action=run id={item_id} gate={gate}). Only a person, who runs "
        f"`ddflow approve {item_id} {gate}`, accepts it otherwise (an agent files that request with "
        f"`ddflow approvals request approve.partial --item {item_id} --target {gate}`)"
    )
