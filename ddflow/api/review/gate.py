"""One gate's review: refusals, the recording of its outcome, and per-item naming."""

from __future__ import annotations

import contextlib
import functools
import inspect
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from ...config import Config
from ...core import clock
from ...core import outcome as O
from ...infra import worktree as W
from ...infra.log._lock import AppendLockTimeout
from ...services import gates as GD
from ...services import identity as ID
from ...services import review as RV
from ...services.completion import changed_paths
from ...services.gates import cancel as CAN
from ...services.gates import measured as GR
from ...services.gates import running as RUN
from ...services.gates.rounds import delta_rounds as _delta_rounds
from ...services.gates.rounds import rounds_used as _rounds_used
from ...services.gates.rounds import uncharged_rounds as _uncharged_rounds
from ...services.gates.unanswered import why_unanswered
from ...services.review import retry as RT
from ...services.review_retriage import settled_by_retriage
from .._base import _load, _load_fresh
from ..gate_guard import closed_item_refusal, wrong_tree_refusal
from ..gates._cancel import may_be_cancelled
from .delta import _DELTA_CUT_HOW
from .findings import (
    _DELTA_KEYS,
    _hold,
    _link_refuted,
    _merge_delta,
    _say_triage_scope,
    _track_rerun_raised,
)
from .records import (
    _panel_evidence,
    _prior_evidence,
    _reason_of,
    _record,
    _reviewed_findings,
    _round_evidence,
)
from .reviewers import _begin_run, active_files


def _order_refusal(
    log, cfg, st, item: str, gate: str, say, defs=None, repo=None
) -> O.Outcome | None:
    """The pipeline-order check, asked BEFORE the review is paid for (one run before
    `implement` reviews an empty diff): a refusal under `block`, else a note said."""
    if not item:
        return None
    it = st.items.get(item)
    diff = (lambda: changed_paths(repo, it)) if repo is not None and it else None
    order = GR.check_order(log, cfg, st, item, gate, recording=True, defs=defs, diff=diff)
    if order.refusal:
        return O.refused(
            "review",
            order.refusal,
            id=item,
            gate=gate,
            outcome="",
            findings=[],
            how="",
            text=order.refusal,
        )
    if note := order.note(gate, cfg.gates.enforce_order):
        say(note)
    return None


def _log_started(log, it, item: str, gate: str) -> None:
    """The review's start, so reviewer latency (started -> outcome) is derivable (B7ed5137d45).
    Only for a real item: a diff reviewed with no item has no gate to start.

    Best effort: the marker is a derivation input, not the review's work. Under host load
    another agent's command can hold the events append lock past its bound, so the append
    raises `AppendLockTimeout` -- losing the start marker must not abort the review before a
    reviewer runs (bug B343c1e3cac). The outcome the review records afterwards retries the
    lock (`[lease].record_lock_wait_s`), so only the latency pairing is lost, not the review."""
    if it is not None:
        try:
            log.append("gate.started", item, {"gate": gate})
        except AppendLockTimeout:
            return


#: The synthetic key of the per-item review lock: it names no gate, so it never collides
#: with a command gate's started-marker, and a dead one is skipped by the dead-run sweep.
_REVIEW_LOCK_GATE = "review"


def _review_expected_s(repo: Path) -> int:
    """How long a review may take at most: the reviewers' total budgets, summed (a chain tries
    them one after another). The registered run says it, so a lane waiting on it is in flight
    (`running.in_flight`) for that long and no longer. A reviewer whose budget is unset or
    malformed adds nothing (it never zeroes the others'); 0 when none has a usable budget."""
    try:
        reviewers = list(RV.load_reviewers(repo) or [])
    except (OSError, ValueError, TypeError):  # advisory: registered with no expected duration
        return 0
    total = 0
    for r in reviewers:
        try:
            total += max(0, int(r.total_budget_s))
        except (AttributeError, OverflowError, TypeError, ValueError):
            continue
    return total


def _claim_or_refuse_twin(repo: Path, item: str, sha: str) -> tuple[Any, O.Outcome | None]:
    """(marker, refusal): claim the per-ITEM review lock, or refuse a second review of the
    same item while one is live (B8664a1e0c6). Its record is per item, not per gate or per
    commit, so a second `ddflow review` of the item -- any gate, any commit -- races the
    first for the same gate records, and the first to take the lock reviews while the second
    sees its marker and refuses. Held across the WHOLE call (all of the item's gates), not
    per gate. The lock uses a synthetic key that is no gate, so it never collides with a
    command gate's marker and a dead one is skipped by the sweep. (None, None) when there is
    no item (nothing is recorded, nothing to race); a marker the filesystem could not write
    is refused too, because without it a concurrent review could not be refused."""
    if not item:
        return None, None
    marker, twin = RUN.claim_started(
        repo, item, _REVIEW_LOCK_GATE, sha, same_commit=False, expected_s=_review_expected_s(repo)
    )
    if twin is not None:
        return None, O.nothing(
            "review",
            f"this item's gates are already being reviewed (pid {twin.pid}, since "
            f"{twin.at}); wait for it -- a second review would only race it for the one "
            f"outcome and pay the reviewer twice. A review can start once the first ends.",
            id=item,
        )
    if marker is None:
        return None, O.nothing(
            "review",
            f"the review could not write its started-marker for {item}; refusing rather "
            f"than run without the concurrent-review lock",
            id=item,
        )
    if (lock := _LOCK.get()) is not None:
        lock.took(marker)
    return marker, None


def review_in_flight(repo: Path, item: str) -> O.Outcome | None:
    """The refusal `_claim_or_refuse_twin` would give, asked without claiming anything: a live
    review of ``item`` on this host, or None. `review --detach` asks it before it detaches, so a
    review that would only be refused in its job log is refused to the caller (B6fc5db6a69)."""
    twin = RUN.live_run_any(repo, item, _REVIEW_LOCK_GATE) if item else None
    if twin is None:
        return None
    return O.nothing(
        "review",
        f"this item's gates are already being reviewed (pid {twin.pid}, since {twin.at}); wait "
        f"for it -- a second review would only race it for the one outcome and pay the reviewer "
        f"twice. A review can start once the first ends.",
        id=item,
    )


def _unknown_item(repo: Path, item: str, agent: str, gate: str) -> O.Outcome | None:
    """A refusal for an `item` the queue does not hold, else None.

    Checked before anything is recorded: the fold creates an item for an unknown subject, so
    a typo'd id would otherwise gain a phantom task carrying the review's outcome (B8d9e8108f8).
    """
    if not item:
        return None
    it = _load(repo, agent)[2].items.get(item)
    if it is not None and not it.removed:
        return None
    gone = " (it was removed from the queue)" if it is not None else ""
    return O.failed("review", f"no such item {item!r}{gone}", id=item, gate=gate)


def _review_gate_names(gate: str) -> list[str]:
    return list(dict.fromkeys(name.strip() for name in gate.split(",") if name.strip())) or [gate]


def review_gate_refusal(
    repo: Path, item: str, gate: str, *, definitions: dict[str, GD.GateDef] | None = None
) -> O.Outcome | None:
    """Validate all names before reviewing, recording a cancellation, or launching a job."""
    if definitions is None:
        definitions = GD.load_gates(repo, Config.load(repo))
    undeclared = [name for name in _review_gate_names(gate) if name not in definitions]
    if not undeclared:
        return None
    # A reviewer can name a custom gate without a separate [gate.*] block.
    routed = {name for reviewer in RV.load_reviewers(repo) for name in reviewer.gates}
    for name in undeclared:
        if name not in routed:
            return O.refused("review", f"unknown review gate {name!r}", id=item, gate=name)
    return None


def _misplaced(repo, item, agent, gate, branch, commit, called_from, force, reason):
    """A refusal (B8b2dafcbf3) for a review of a finished item, or from the wrong tree."""
    if not item:
        return None
    it = _load(repo, agent)[2].items.get(item)
    # `--commit` is the after-merge review: recorded against the item, done or not.
    why, _ = (
        ("", "")
        if commit
        else closed_item_refusal(it, force=force, reason=reason, what=f"reviewing {gate}")
    )
    if not why and not (branch or commit):
        why = wrong_tree_refusal(repo, _load(repo, agent)[2], it, called_from)
    return O.refused("review", why, id=item, gate=gate) if why else None


class _Lock:
    """The review lock this call took, which its owner may have ended (`gate cancel ITEM review`)
    while the signal is caught. `_claim_or_refuse_twin` reports it here (`_LOCK`)."""

    def __init__(self, repo: Path, agent: str) -> None:
        self.repo, self.agent = repo, agent
        self.marker: RUN.Marker | None = None
        self._held = contextlib.ExitStack()

    def __enter__(self) -> _Lock:
        self._token = _LOCK.set(self)
        return self

    def __exit__(self, *exc: Any) -> None:
        _LOCK.reset(self._token)
        self._held.close()

    def took(self, marker: RUN.Marker) -> None:
        self.marker = marker
        log, cfg, _st = _load(self.repo, self.agent)
        self._held.enter_context(may_be_cancelled(marker, log, cfg))

    def cancelled_by(self) -> str:
        return CAN.cancelled_by(self.marker)


_LOCK: ContextVar[_Lock | None] = ContextVar("ddflow_review_lock", default=None)


def _ended_how(signame: str, by: str) -> str:
    return f"cancelled by {by} (`ddflow gate cancel`)" if by else f"terminated by {signame}"


def _ends_on_signal(fn):
    """`fn` (a `review`) with SIGTERM/SIGHUP -- the usual `timeout` -- turned into a said and
    recorded `unavailable` (`_terminated`) instead of a silent death (Bed9d75dd1c)."""
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        bound = sig.bind(*a, **kw)
        bound.apply_defaults()
        started_at = clock.now_iso()
        _begin_run()  # forget prior runs BEFORE the guard can checkpoint their files (B982d306cc8)
        lock = _Lock(bound.arguments["repo"], bound.arguments["agent"])
        try:
            with RUN.terminating(lambda: _record_kill_facts(bound.arguments), lock.cancelled_by):
                with lock:
                    return fn(*a, **kw)
        except RUN.RunTerminated as stop:
            args = dict(bound.arguments)
            return _terminated(args, stop.signame, started_at, stop.facts, stop.by)

    return wrapper


def _record_kill_facts(args: dict[str, Any]) -> bool:
    """`[gates].record_kill_facts` for the repo a review was asked about (on when unreadable)."""
    try:
        return bool(Config.load(args["repo"]).gates.record_kill_facts)
    except (KeyError, OSError, ValueError, AttributeError):
        return True


_NOTHING_REVIEWED = "nothing was reviewed, which is not a pass"


def _terminated_gate(
    repo, log, cfg, st, item: str, gate: str, stop: RUN.RunTerminated, called_from, gates
) -> str:
    """One gate's record for a review ``stop`` cut short; returns the reason recorded.

    Chunks already checkpointed (bug B982d306cc8) become a `partial` record that keeps their
    findings -- a killed background shell loses no reviewer work; none become `unavailable`."""
    signame, facts, how = stop.signame, stop.facts, _ended_how(stop.signame, stop.by)
    files = active_files(item, gate)
    reviewed = sorted({c for f in files for c, _r in f.chunks()})
    if not reviewed:
        reason = f"the review was {how} before a reviewer finished: {_NOTHING_REVIEWED}"
        # The record carries WHAT killed it (bug B-ddflow-review-force-duplicate-round): a
        # later run over the same record must be able to say "this repeats an attempt whose
        # reviewers were paid and their findings lost", not re-run it as a fresh round.
        _record(
            repo, log, cfg, st, item, gate, "unavailable", called_from, gates,
            reason=reason,
            evidence={
                "review_kind": "delta", "status": "UNAVAILABLE", "terminated_by": signame,
                **({"kill": facts} if facts else {}),
            },
        )  # fmt: skip
        return reason
    evidence: dict[str, Any] = {
        "review_kind": "delta",
        "terminated_by": signame,
        **({"kill": facts} if facts else {}),
        "status": "PARTIAL",
        "reviewed": reviewed,
        "chunk_findings": [fd for f in files for fd in f.findings()],
    }
    # What a RESUME needs to skip the finished chunks (bug Bd8c4e1d8d6): the cut's identity,
    # checkpointed by the runner the moment it knew the chunks. Without it a later run cannot
    # tell which chunk numbers still mean something, so it re-runs every chunk from scratch.
    plan = next((f.plan_meta() for f in files if f.plan_meta()), {})
    for key in ("reviewer", "diff_sha", "chunks_total", "max_chunk_chars", "wanted"):
        if key in plan:
            evidence[key] = plan[key]
    cap = cfg.review.max_rounds
    if not (0 < cap <= _uncharged_rounds(st.items.get(item), gate)) and (
        free := RT.uncharged(evidence, cfg.review.partial_min_share)
    ):
        evidence["round_uncharged"] = free
    evidence.setdefault(
        "coverage", f"{len(reviewed)}/{evidence.get('chunks_total') or '?'} chunk(s) reviewed"
    )
    for f in files:
        evidence.update(f.evidence())
    reason = (
        f"the review was {how} mid-round after {len(reviewed)} chunk(s) "
        f"were reviewed ({', '.join(str(c) for c in reviewed)}); those findings are "
        f"checkpointed, the remaining chunks were not reviewed, which is not a pass"
    )
    _record(
        repo, log, cfg, st, item, gate, "partial", called_from, gates,
        reason=reason, evidence=evidence,
    )  # fmt: skip
    return reason


def _terminated(
    args: dict[str, Any],
    signame: str,
    started_at: str,
    facts: dict[str, Any] | None = None,
    by: str = "",
) -> O.Outcome:
    """A review ended by SIGTERM/SIGHUP (the usual `timeout`) before its reviewers finished:
    said, and recorded per gate asked. See `_terminated_gate` for what is recorded, and
    `_keep_reviewed_round` for why a delta never over a round this run already recorded
    (Bed9d75dd1c)."""
    repo, item = args["repo"], args["item"]
    stop = RUN.RunTerminated(signame, facts, by)
    fallback = (
        f"the review was {_ended_how(signame, by)} before a reviewer finished: {_NOTHING_REVIEWED}"
    )
    reasons: list[str] = []
    kept: list[str] = []
    log, cfg, st = _load(repo, args["agent"])
    it = st.items.get(item) if item else None
    gates = GD.load_gates(repo, cfg)
    if (refused := review_gate_refusal(repo, item, args["gate"], definitions=gates)) is not None:
        return refused
    if it is not None:  # an id no item has is never recorded (B8d9e8108f8)
        for g in _review_gate_names(args["gate"]):
            rec = it.gates.get(g) if it else None
            if rec and rec.outcome and clock.epoch(rec.at) >= clock.epoch(started_at):
                kept.append(f"{g} = {rec.outcome}")  # this run already recorded it
                continue
            reasons.append(
                _terminated_gate(repo, log, cfg, st, item, g, stop, args["called_from"], gates)
            )
    reason = "; ".join(reasons) if reasons else fallback
    if kept:
        reason += f" (already recorded by this run: {', '.join(kept)})"
    return O.nothing(
        "review",
        reason,
        id=item,
        gate=args["gate"],
        outcome="unavailable",
        findings=[],
        text=reason,
    )


def _free_round(it, gate: str, cfg, evidence: dict, say) -> bool:
    """Whether this record charges no round: the retry of a partial round, or a thin partial
    round (`RT.uncharged`; marked `round_uncharged` here). At most `max_rounds` thin rounds stay
    free, so a reviewer that is always cut short cannot loop without the budget moving
    (r-bounded-everything)."""
    if evidence.get("retry_of_partial"):
        return True
    cap = cfg.review.max_rounds
    if 0 < cap <= _uncharged_rounds(it, gate):
        return False
    free = RT.uncharged(evidence, cfg.review.partial_min_share)
    if free:
        evidence["round_uncharged"] = free
        say(f"→ {free['why']}")
    return bool(free)


def _record_review(  # noqa: PLR0913 -- everything the run knew when it finished
    repo, log, cfg, st, it, item: str, gate: str, outcome: str,
    *, called_from, gates, say, best, results, keeps, extra_evidence, scope, named=None,
) -> str:  # fmt: skip
    """Write the review's outcome against ``it`` and say so; the outcome recorded (a pass
    over untriaged findings of an earlier round is held, see `_hold`).

    ``best`` is the identifying pass -- its status/coverage/kept reply -- while ``named`` is
    the reviewer the record NAMES: for a failed gate, the one whose finding blocked it (bug
    B3113b1f522), else ``best``. Naming the failing reviewer must not re-purpose a PARTIAL
    reviewer as the identifying pass (which would misstate the round's coverage)."""
    named = best if named is None else named
    taken, kind, done, forced, how, diff_chars, snapshot = scope
    evidence = {
        **best.evidence(),
        "diff_source": how,
        "diff_chars": diff_chars,
        **_round_evidence(taken, kind, done, best.status, forced, _delta_rounds(it, gate)),
        **(keeps[best.reviewer].evidence() if best.reviewer in keeps else {}),
        **_panel_evidence(results, log.root),
        **(extra_evidence or {}),
        **snapshot,
    }
    if named is not best:
        # Attribution only: the identifying pass's status/coverage stay `best`'s.
        evidence["reviewer"] = named.reviewer
        evidence["model"] = named.model
        evidence["family"] = named.family
    reviewed = (
        _reviewed_findings(results) if results is not None else best.evidence()["chunk_findings"]
    )
    evidence["chunk_findings"] = reviewed
    evidence["findings"] = len(reviewed)
    evidence["titles"] = [f["title"] for f in reviewed[:10]]
    if _free_round(it, gate, cfg, evidence, say):
        evidence["rounds"] = done  # a free round (retry of a partial, or a thin one) is no round
        evidence.pop("round", None)
    if kind == "chunk" and it is not None:
        # A re-run of part of a DELTA round stays that delta's record: the next --chunk
        # needs its start and which findings are its own (B00e6b5a540).
        prior = _prior_evidence(it.gates.get(gate))
        # `delta_from` only when this re-run WAS cut from it, not from the user's own ref
        keys = [k for k in _DELTA_KEYS if k != "delta_from" or how.startswith(_DELTA_CUT_HOW)]
        evidence.update({k: prior[k] for k in keys if k in prior and k not in evidence})
        _track_rerun_raised(evidence, prior, best)
    held = _merge_delta(log, it, gate, kind, best.status, evidence, say)
    clean_pass = outcome == "passed"
    linked = _link_refuted(log, it, gate, reviewed, say)
    if linked:
        held = max(0, held - len(linked))
    outcome, reason = _hold(outcome, _reason_of(named, reviewed), held, say)
    if clean_pass and outcome == "failed":
        evidence["held_pass"] = True
    _record(
        repo, log, cfg, st, item, gate, outcome, called_from, gates,
        reason=reason, evidence=evidence, by=named.model,
    )  # fmt: skip
    if linked:
        say(
            f"→ auto-linked finding(s) {', '.join(linked)} of {item}.{gate} to the item's "
            f"refuted triage (bug B74d5c39e6e): the claim was already refuted, its probe "
            "stands on this gate too"
        )
    say(f"\nrecorded {item}.{gate} = {outcome} (reviewer {named.reviewer}, family {named.family})")
    _say_triage_scope(say, results, named, evidence)
    _say_retriage_settles(repo, log, item, gate, outcome, say)
    return outcome


def _say_retriage_settles(repo: Path, log, item: str, gate: str, outcome: str, say) -> None:
    """After a failed round: when every finding it raised already has a verdict (triage
    carries over by digest) and the budget is spent, say that a re-triage settles the gate,
    so the next step is not another forced round (bug B8243ea43e2)."""
    if outcome != "failed":
        return
    _log, cfg, st = _load_fresh(repo, log.agent_id)
    it = st.items.get(item)
    if it is None or why_unanswered(it, gate):  # another reviewer's failure: no triage settles it
        return
    hint = settled_by_retriage(
        item,
        gate,
        it.gate_outcome(gate),
        GD.triage_counts(it, gate),
        _rounds_used(it, gate),
        cfg.review.max_rounds,
    )
    if hint:
        say(f"→ {hint}")


def _name_the_item(
    repo: Path,
    cfg,
    st,
    item: str,
    gate: str,
    agent: str,
    say,
    extra: dict[str, Any] | None,
    called_from: Path | None = None,
) -> dict[str, Any] | None:
    """Say, loudly, WHICH item this review is recorded against and whose it is
    (DX-review-item-from-cwd). A review launched from a backgrounded shell chain once
    recorded a failed gate on another agent's item; nothing said whose it was.

    No item named: the working tree is reviewed and NOTHING is recorded, said as such. An
    item whose live lease another agent holds: a WARNING and a line in the gate's evidence
    (not a refusal: agents of one clone may review each other's items, D-mu-bugfix-answers).
    Standing in the tree the lease made under the DEFAULT (derived) identity is being the
    holder, not another agent -- the agent whose `claim` made that tree is usually not the
    default derived name it is called by, so it is not warned "another agent's item"
    (B090201fcef); heartbeat renews on the holder's behalf from that same tree.
    """
    if not item:
        say(
            f"→ no item named: reviewing the working tree, and recording nothing for {gate}. "
            "Name the item (`ddflow review <id>`) to record the outcome."
        )
        return extra
    it = st.items.get(item)
    lease = it.lease if it else None
    if lease is None or not lease.live(time.time(), cfg.lease.grace_s):
        if it is not None and it.state not in ("done", "abandoned"):
            say(
                f"→ note: {item} has no live lease: this review is recorded against it all the same."
            )
            return {**(extra or {}), "reviewed_unleased": True}
        return extra
    who = ID.resolve(repo, cfg, agent)
    me = who.id
    if me == lease.holder:
        return extra
    if (
        called_from is not None
        and who.source == "derived"
        and _in_its_own_tree(repo, lease.worktree, called_from)
    ):
        # Standing in the tree the lease made IS being its holder under the DEFAULT
        # (derived) identity: not "another agent's item", so no warning (B090201fcef). An
        # EXPLICIT `--agent`/`DDFLOW_AGENT` (an `env`/`config` declaration) is a declaration
        # the caller is NOT that holder, so it still warns below.
        return extra
    say(
        f"→ WARNING: {item} is leased to {lease.holder}, and you are {me}: this review is "
        f"recorded against {lease.holder}'s item. If that is not what you meant, it was the "
        f"wrong item (or the wrong --agent): ask {lease.holder} to re-run the gate."
    )
    return {**(extra or {}), "reviewed_for_holder": f"{me} reviewed {lease.holder}'s {item}"}


def _in_its_own_tree(repo: Path, stored: str, called_from: Path) -> bool:
    """Is `called_from` the tree a lease records? `claim_tree._in_leased_tree` for a start
    path, kept here so the review naming does not import the lifecycle layer."""
    here = W.current(called_from)
    if here is None or not stored:
        return False
    return W.load_path(repo, stored).resolve() == here.path.resolve()


def _say_selection(selected, say) -> None:
    """What the pool and route stages decided, said: a skipped candidate is never silent."""
    for line in selected.notes:
        say(f"→ {line}")
    if selected.agent:
        say(f"→ route: {selected.agent}")


def _early_refusal(flags, log, cfg, st, item: str, gate: str, say, defs=None, repo=None):
    """The first reason to refuse before any work: contradicting flags, then the order. (Not
    `a or b`: a refusal is falsy.)"""
    conflict = _flag_conflict(*flags, item, gate)
    return (
        conflict
        if conflict is not None
        else _order_refusal(log, cfg, st, item, gate, say, defs, repo)
    )


def _intent_missing(item: str, gate: str, how: str) -> O.Outcome:
    return O.failed(
        "review",
        "--intent is required: the reviewer flags where the diff and the stated "
        "intent disagree, so without it there is nothing to disagree with.",
        id=item,
        gate=gate,
        outcome="",
        findings=[],
        how=how,
        text="",
    )


def _flag_conflict(full: bool, force: bool, delta: bool, item: str, gate: str) -> O.Outcome | None:
    """`--full` against `--delta`: a full round and a delta contradict each other. `--force`
    is past the round budget, not a kind of round, so a forced round may be a delta
    (Ba93aec8448)."""
    if not (full and delta):
        return None
    return O.failed(
        "review",
        "--full and --delta contradict each other: --full is a full round, --delta "
        "reviews only what changed since the reviewed head.",
        id=item,
        gate=gate,
        outcome="",
        findings=[],
        text="",
    )
