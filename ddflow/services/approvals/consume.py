"""Spend an approval at a gated command's refusal site (RA-consume, D-RA-1).

`operator_gate` is what a site asks once it knows the caller is an agent (the person-at-a-terminal
path is unchanged and never comes here). With an approval id it recomputes the canonical digest
from the state NOW and spends one use under the log lock; without one it files the request
(`[approvals].auto_request`) and returns the route. The effect the site then writes carries the
returned `stamp`. The agent identity cannot answer, widen or replay: every check below reads the
ask engine's record, and `engine.judge` re-verifies the answer's own proof.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...config import Config
from ...core import clock
from ...core.handlers.asks import ANSWERED, asks_of
from ...core.model import fold
from ...infra import worktree as W
from ..ask import engine as E
from ..logview import log_view, view_state
from . import harness as H  # registers the level verifier of the harness channel
from . import hints, sites
from . import policy as PO
from . import request as R
from .canon import Canon


@dataclass(frozen=True)
class Decision:
    ok: bool
    message: str = ""
    #: What the effect event records: who approved, by which channel and level, the digest.
    stamp: dict[str, Any] = field(default_factory=dict)
    ask_id: str = ""
    use: str = ""  #: the id of the use `spend` recorded, for `give_back`


def _route_repo(log) -> Path | None:
    """The repo a refusal must name in its route, or None when the follow-up run from this
    same location already reaches the log (Bce739b2ffe).

    A request is filed in ``log.root``. The route's ``ddflow approvals ask/approve/attest``
    commands re-resolve the repo from WHERE THE AGENT RUNS THEM. When that is this process's
    own cwd (the normal agent harness, or a fixture that runs in its repo), naming ``--repo``
    is noise; only when the log lives under a repo this cwd does not resolve to does the
    follow-up need ``--repo <log.root>`` repeated (the ``cd /tmp; --repo WT`` repro)."""
    root = getattr(log, "root", None)
    if root is None:
        return None
    root = Path(root)
    try:
        here = W.repo_root(Path.cwd())
    except W.GitError:
        here = None  # run from outside any repo: the default reaches a different place
    return root if here != root else None


def route(
    ask_id: str, canon: Canon, *, new: bool, chat: bool = False, repo: Path | str | None = None
) -> str:
    s = canon.site
    state = "requested" if new else "is still waiting"
    head = f"approval {ask_id} {state} for '{canon.verb}'"
    if s.tier == sites.T3 and chat:
        return (
            f"{head} (tier T3, level L{s.min_level}+): the operator opted in to typed chat "
            "answers on this host (rated L2-typed). "
            + hints.typed_only(ask_id, "", f"ddflow approvals attest {ask_id}", repo=repo)
            + f" Once it is recorded, re-run this command with --approval {ask_id}."
        )
    if s.tier == sites.T3:
        return (
            f"{head} (tier T3, level L{s.min_level}+): not approvable over chat here (a signed "
            "approval is not available and typed chat answers are not enabled on this host, or a "
            "layer forbids them); the operator does this themselves at their own terminal."
        )
    return (
        f"{head} ({s.tier}, level L{s.min_level}+): the operator "
        f"approves it with {hints.terminal_answer(ask_id, s.min_level, repo=repo)} (or answers it over a "
        f"channel they use). " + hints.route(ask_id, repo=repo)
    )


def _problem(
    row: dict[str, Any] | None, canon: Canon, now: float, level: int, cfg: Config | None = None
) -> str:
    if row is None or not row["verb"]:
        return "no such approval request"
    ask_id = row["id"]
    if row["verb"] != canon.verb:
        return f"{ask_id} is an approval for '{row['verb']}', not '{canon.verb}'"
    # Not owner-gated: the digest binds the ACTION (verb, item, target, args, state), not the
    # actor, and `judge` below re-verifies the answer. A successor lane re-running the same act
    # may spend a predecessor's granted answer, so a dead agent does not orphan it (B86be969daf).
    if said := row.get("denied_since"):
        return f"the person has denied this act since ({said}): request a new approval"
    if row["state"] != ANSWERED:
        state = E.status(row, now)
        return f"{ask_id} is {state}" + (
            ": the operator has not answered it yet" if state == "pending" else ""
        )
    if row["outcome"] != E.APPROVED:
        return f"{ask_id} was denied by {row['answered_by']}"
    # The digest binds the action without the actor. A pre-existing approval's stored digest
    # was computed over the legacy record that signed ``requested_by``; accept it too so an
    # already-granted, unspent answer is not stranded when the actor leaves the digest.
    stored = row["digest"]
    if stored != canon.digest() and stored != canon.digest_named(row["requested_by"]):
        return (
            f"{ask_id} is of other state than this command acts on now (the command, its "
            "arguments, the gate's outcome or the findings changed): request a new approval"
        )
    verdict = E.judge(row, stored)
    if not verdict.ok:
        return verdict.reason
    if level < row["min_level"] and not H.typed_t3(row, cfg or Config(), level):
        return (
            f"{ask_id} was answered at a level that holds up as L{level} but '{canon.verb}' "
            f"needs L{row['min_level']}"
            + (" (a signed approval; none is available)" if row["min_level"] >= sites.L4 else "")
        )
    answered = clock.epoch(row["answered_at"], default=0.0)
    if row["use_ttl_s"] > 0 and now > answered + row["use_ttl_s"]:
        return f"{ask_id} was answered more than {row['use_ttl_s']}s ago: request a new approval"
    if row["used"] >= row["uses"]:
        return f"{ask_id} is spent ({row['used']} of {row['uses']} use(s))"
    return ""


def _identity_note(row: dict[str, Any] | None, canon: Canon) -> str:
    """Name who requested the approval and who presents it when they differ (bug B52859d5e96):
    the digest binds the command, not the identity (B86be969daf), so a refusal is never
    about the identity, and a lane running under another one must not chase it."""
    if row is None or not row.get("requested_by") or row["requested_by"] == canon.agent:
        return ""
    return (
        f" (requested by {row['requested_by']}, presented as {canon.agent}: an approval binds "
        "the command, not the identity, so the identity is not why this was refused)"
    )


def _looked_up(log, ask_id: str) -> dict | None:
    """The ask's row: the part of a check that READS the log (a fold of every event). Run it
    outside the lock (`spend`); the log is proved unchanged under it. The level of the answer
    is NOT read here: it depends on a file outside the log, which the log's mark cannot vouch
    for, so `_judged` reads it where the verdict is made."""
    with log_view():
        state = view_state(log)
        row = asks_of(state).get(ask_id)
        if row is None:
            return None
        said = E.denial(state, row["subject"])
    # a copy: an outer view moves its State
    return {**row, **({"denied_since": said["id"]} if said and said["id"] != ask_id else {})}


def _judged(
    row: dict | None, canon: Canon, ask_id: str, *, now: float, cfg: Config | None
) -> Decision:
    """The verdict on a looked-up ask at ``now``. Under the lock in `spend`, so the level of a
    harness answer (a file outside the log) is read once, with the lock held."""
    level = E.verified_level(row, cfg) if row is not None else 0
    if why := _problem(row, canon, now, level, cfg):
        return Decision(False, f"refusing: {why}.{_identity_note(row, canon)}", ask_id=ask_id)
    assert row is not None
    grade = H.GRADE_T3_CHAT if H.typed_t3(row, cfg or Config(), level) else ""
    return Decision(
        True,
        stamp={
            "ask": ask_id,
            "approved_by": row["answered_by"],
            "via": row["via"],
            "level": level,
            "digest": row["digest"],
            "proxy": canon.agent,
            **({"grade": grade} if grade else {}),
        },
        ask_id=ask_id,
    )


def _checked(log, canon: Canon, ask_id: str, *, now: float, cfg: Config | None) -> Decision:
    """Validate ``ask_id`` against ``canon`` with no side effect: the spendable proof, or the
    refusal. `spend` records the use (under the lock); `check` returns this WITHOUT recording
    one, so a caller can refuse before a side effect and `spend` only once it landed
    (B527b0a518c)."""
    return _judged(_looked_up(log, ask_id), canon, ask_id, now=now, cfg=cfg)


def check(
    log, canon: Canon, ask_id: str, *, now: float | None = None, cfg: Config | None = None
) -> Decision:
    """Like [`spend`], but validate WITHOUT recording a use (no lock, no `ask.consumed`). Spend
    the validated approval only once the caller's side effect has succeeded; a refused spend
    here has already cost it (B527b0a518c)."""
    now = clock.now_utc().timestamp() if now is None else now
    return _checked(log, canon, ask_id, now=now, cfg=cfg)


def spend(
    log, canon: Canon, ask_id: str, *, now: float | None = None, cfg: Config | None = None
) -> Decision:
    """Check ``ask_id`` against ``canon`` and, if it holds, record one use. All under the lock."""
    # The fold that finds the ask runs OUTSIDE the lock (a 190k-event fold held it for 4 s);
    # under it the log is only proved unchanged, and the verdict is judged there, with the
    # clock read INSIDE the lock: waiting for it must not make an expiry look earlier.
    with log_view(), log.decide_then_append(lambda: _looked_up(log, ask_id)) as row:
        now = clock.now_utc().timestamp() if now is None else now
        d = _judged(row, canon, ask_id, now=now, cfg=cfg)
        if d.ok:
            used = log.append(
                "ask.consumed",
                ask_id,
                {
                    "id": ask_id, "by": canon.agent, "verb": canon.verb, "digest": d.stamp["digest"],
                    **({"grade": d.stamp["grade"]} if "grade" in d.stamp else {}),
                },
            )  # fmt: skip
            d = replace(d, use=used.id)
            _SPENT_HERE.add(used.id)
    return d


#: The ids of the uses this process spent: it alone may give one back.
_SPENT_HERE: set[str] = set()


def give_back(log, ask_id: str, use: str, *, why: str) -> bool:
    """Give back ``use`` (`Decision.use`) of ``ask_id``, spent by THIS process for an effect that
    never happened, once it KNOWS that nothing happened. The use is spent first, so two runs never
    share it and a killed one keeps it spent. What a wrong return could buy is bounded by the
    approval's own digest (a review's holds the round's number). The approval's time to be used runs
    on from its answer. False when that use is not there (given back already) or not this run's."""
    with log_view(), log.decide_then_append(lambda: _looked_up(log, ask_id)) as row:
        held = row["consumed"] if row is not None else []
        if use not in _SPENT_HERE or not any(
            (c["use"], c["by"]) == (use, log.agent_id) for c in held
        ):
            return False
        log.append("ask.returned", ask_id, {"id": ask_id, "use": use, "why": why})
    return True


#: `--approval request`: the agent asks for the approval now (sites that must not file one on
#: every refusal, because the refusal is routine: a premature `complete`).
REQUEST = "request"


def operator_gate(  # noqa: PLR0913 -- one keyword per facet of the question; all keyword-only
    log,
    cfg: Config,
    canon: Canon,
    *,
    approval_id: str = "",
    reason: str = "",
    now: float | None = None,
    auto: bool = True,
    defer: bool = False,
    extra=None,
    facts: dict | None = None,
    known: Callable[[Any], Decision | None] | None = None,
    rule_note: str | None = None,
) -> Decision:
    """The one question an agent-refusing site asks. Never answers for a person. ``auto`` False:
    file no request unless the agent says `--approval request`. ``defer`` True records a standing
    rule's answer without its spend (the pins rule: the recipe re-records later; Bebbcb8261c). ``known``
    (given the state) finds the request that already stands for this act under another digest, asked
    before one more is filed; ``rule_note`` replaces what is said of the standing pins rule."""
    if approval_id and approval_id != REQUEST:
        return spend(log, canon, approval_id, now=now, cfg=cfg)
    state = fold(log.read_all(), strict=False)
    # `--approval request` is the agent deciding to ask a person: a standing auto-approval
    # must not answer for it, window or not (Bef8d328af3). Only when the agent has NOT named
    # "request" may a standing rule supply the person's stand-in stamp.
    said = E.denial(state, canon.subject())  # a person's no beats every standing rule
    if (
        approval_id != REQUEST
        and not said
        and (
            stamp := PO.apply(log, cfg, state, canon, reason=reason, consume=not defer, facts=facts)
        )
    ):
        return Decision(True, stamp=stamp, ask_id=stamp["ask"])
    if not approval_id and not auto:
        # `operator_gate` owns the 'refusing: ' prefix on EVERY refusal, this steering
        # message included (B-consume-refusal-prefix-owner): callers pass the message
        # through untouched instead of re-deriving it from prose.
        return Decision(
            False,
            f"refusing: to ask the operator to approve '{canon.verb}' for "
            f"{canon.item or 'this'}, re-run with `--approval {REQUEST}`: a request id comes "
            "back and the operator answers it in chat.",
        )

    if known is not None and (stands := known(state)) is not None:
        return stands
    filed = R.file(
        log,
        cfg,
        state,
        canon,
        reason=reason,
        now=now,
        auto=approval_id != REQUEST,
        dedupe=not PO.retry_armed(cfg, canon),
        extra=extra,
    )
    if filed is None:
        return Decision(
            False,
            f"refusing: '{canon.verb}' is the operator's act; file a request with "
            "`ddflow approvals request`, have them approve it, then re-run with --approval ID.",
        )
    no = (
        f" The person denied this on {said['answered_at'][:10]} ({said['id']}): no standing rule "
        "answers it until they approve it."
        if said
        else ""
    )
    return Decision(
        False,
        "refusing: "
        + route(
            filed.id,
            canon,
            new=filed.new,
            chat=H.chat_t3(cfg),
            repo=_route_repo(log),
        )
        + (
            PO.pins_rule_note(state, cfg, canon, asked=approval_id == REQUEST)
            if rule_note is None
            else rule_note
        )
        + no,
        ask_id=filed.id,
    )
