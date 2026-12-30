"""Multi-gate review routing, approval preflight, and combined record settlement.

Split out of ``run.py`` (r-small-files). This is the multi-gate service; ``run.py``
keeps the public dispatch and single-gate execution. Legacy aliases stay on ``run``:
lookups through that module preserve its established monkeypatch/test seams without
an eager parent/child import cycle.
"""

from __future__ import annotations

import secrets
import sys
from pathlib import Path
from typing import Any

from ...config import Config
from ...core import clock, unidiff
from ...core import outcome as O
from ...core.digest import content_digest
from ...core.globs import match
from ...core.handlers.asks import asks_of
from ...services import gates as GD
from ...services import grants as GNT
from ...services import review as RV
from ...services.approvals import consume as CN
from ...services.approvals.canon import Canon
from ...services.gates.rounds import delta_rounds as _delta_rounds
from ...services.gates.rounds import full_rounds as _full_rounds
from ...services.gates.rounds import rounds_used as _rounds_used
from ...services.review.lens import LENSES as _LENSES
from .._base import _load
from .failover import reviewer_order
from .findings import _link_refuted
from .scope import ForcedGates, _budget_on_grants, _grant_ctx, _justification, forced_together


def _run():
    """The public dispatcher, resolved lazily to preserve its compatibility aliases."""
    return sys.modules[f"{__package__}.run"]


def _combined_change_lines(cfg, st, args, plain: bool, alike: bool) -> tuple[int, bool]:
    """Diff size and whether this scope is eligible to combine; zero is a real size."""
    approved_delta = (
        args["force"]
        and args["approval"] not in ("", "request")
        and args["delta"]
        and not (args["chunks"] or args["commit"] or args["base"])
    )
    if not ((plain or approved_delta) and alike):
        return 0, False
    under = int(cfg.review.combined_under_lines or 0)
    if under > 0 or (args["force"] and args["approval"]):
        return _run()._changed_lines(cfg, st, args), True
    return 0, False


def _any_gate_over_cap(it, gates: list[str], cap: int) -> bool:
    """Any named gate already spent its capped review rounds."""
    return it is not None and cap > 0 and any(_rounds_used(it, g) >= cap for g in gates)


def _approved_forced_order(
    cfg, it, args: dict[str, Any], asked: list[str], eligible: bool, unjustified: bool
) -> list[str] | None:
    """The gate order for one approved forced combined round, or None for normal routing.

    The deepest gate must spend the approval, even when a shallower gate is in budget:
    combining under that in-budget gate could license its capped sibling forever. Name
    breaks equal-round ties, so gate order cannot change the binding.
    """
    if unjustified or not eligible or not (args["force"] and args["approval"]):
        return None
    cap = cfg.review.max_rounds
    if not _any_gate_over_cap(it, asked, cap):
        return None
    return sorted(asked, key=lambda g: (-_rounds_used(it, g), g))


def _review_gates(asked: list[str], args: dict[str, Any]) -> O.Outcome:
    """Several gates in one call: combined when the change is small, else one by one.

    Combined: ONE full review whose intent names every gate's lens, recorded for each gate
    with the same findings and a shared `review_id` (each gate's findings are triaged on
    that gate). Only for a plain review of known lenses (`_LENSES`), served by the same
    reviewers, with every gate in budget and no high-risk file in the change (`_risky_files`:
    two reviews then):
    `--chunk`, `--commit` and `--base` work on one gate's record, as does `--delta` without a
    real multi-gate force approval. An approved
    forced round (including its delta form) stays combined even over the line threshold:
    separating it would spend one single-use approval per gate (Bea2c015b5e, B9b814e16c8).
    The delta form upgrades to a full review of the same tree. An agent's unapproved forced
    call is preflighted against every capped sibling before any gate runs, and asks ONE approval
    for all of them, whichever way they run (`_forced_gates`); a terminal person's
    reason-forced call, or one fully covered by standing grants, runs gate by gate so each
    gate keeps its own forcing evidence. The change is measured as the changed lines of the
    diff a full review would send.
    """
    log, cfg, st = _load(args["repo"], args["agent"])
    with forced_together(_forced_gates(log, cfg, st, args, asked)):
        return _route_gates(asked, args, log, cfg, st)


def _forced_gates(log, cfg, st, args: dict[str, Any], asked: list[str]) -> ForcedGates | None:
    """The gates one approval is asked for, or was given for: those out of rounds that no grant
    covers, when there are several. An approval filed for one gate keeps its own meaning."""
    item, approval, cap = args["item"], args["approval"], cfg.review.max_rounds
    it = st.items.get(item)
    if it is None or not (args["force"] and approval) or cfg.review.on_exceed == "warn":
        return None
    rounds = []
    for gate in sorted(set(asked)):
        used = _rounds_used(it, gate)
        ctx = _grant_ctx(args["repo"], it, gate, {**args, "gate": gate})
        if 0 < cap <= used and GNT.pick(st, item, gate, True, ctx=ctx) is None:
            rounds.append((gate, used))
    if not rounds[1:]:  # one gate: its own request, as ever
        return None
    together = ForcedGates(item, tuple(rounds))
    if approval != CN.REQUEST:
        row = asks_of(st).get(approval)
        if row is None or row["digest"] != together.canon(log.agent_id).digest():
            return None
    return together


def _route_gates(asked: list[str], args: dict[str, Any], log, cfg, st) -> O.Outcome:
    """`_review_gates`, the choice between one review and one for each gate."""
    repo, item = args["repo"], args["item"]
    under = int(cfg.review.combined_under_lines or 0)
    plain = not (args["chunks"] or args["delta"] or args["commit"] or args["base"])
    alike = all(g in _LENSES for g in asked) and _run()._same_reviewers(repo, asked, cfg=cfg)
    lines, eligible = _run()._combined_change_lines(cfg, st, args, plain, alike)
    risky = _risky_files(cfg, st, args) if eligible else []
    if risky:  # each gate gets its own review, whatever the size and whoever approved a round
        lines, eligible = 0, False
    unjustified = any(
        not _justification(repo, cfg, st, st.items.get(item), {**args, "gate": g})[0] for g in asked
    )
    primary_first = _run()._approved_forced_order(
        cfg, st.items.get(item), args, asked, eligible, unjustified
    )
    if primary_first:
        return _run()._review_combined(primary_first, args, lines, under, log, cfg)
    if (
        0 < lines < under
        and not unjustified
        and not _run()._any_out_of_rounds(cfg, st.items.get(item), asked, args)
    ):
        return _run()._review_combined(asked, args, lines, under, log, cfg)
    refused = _run()._unapproved_forced_preflight(log, cfg, st, args, asked)
    if refused is not None:  # a refusal is falsy
        return refused
    return _run()._review_each(asked, args, _why_apart(risky))


def _why_apart(risky: list[str]) -> str:
    """The line that says why a small change got no combined review, "" when no file is high-risk."""
    if not risky:
        return ""
    more = f" and {len(risky) - 1} more" if len(risky) > 1 else ""
    return f"→ one review per gate: {risky[0]}{more} is high-risk ([review].risk_globs)"


def _unapproved_forced_preflight(log, cfg, st, args, asked) -> O.Outcome | None:
    """Refuse an unapproved mixed-budget attempt before any sibling can run.

    The regular per-gate budget route owns approval requests and standing grants. Asking it
    here for every capped gate preserves those semantics without letting an earlier in-budget
    gate launch a reviewer or record a result first (c52b846203c92017).
    """
    item, approval = args["item"], args["approval"]
    it = st.items.get(item)
    if (
        not item
        or not args["force"]
        or (approval and approval != "request")
        or cfg.review.on_exceed == "warn"
        or not _any_gate_over_cap(it, asked, cfg.review.max_rounds)
    ):
        return None
    for gate in sorted(asked, key=lambda g: (-_rounds_used(it, g), g)):
        used = _rounds_used(it, gate)
        if used < cfg.review.max_rounds:
            continue
        said: list[str] = []
        why, _forced = _budget_on_grants(
            log, args["repo"], cfg, st, it, {**args, "gate": gate}, used, said.append
        )
        if not why:
            continue
        text = "\n".join([*said, why])
        if args["on_progress"]:
            for line in [*said, why]:
                args["on_progress"](line)
        return O.refused(
            "review",
            why,
            id=item,
            gate=gate,
            gates=asked,
            outcome="",
            findings=[],
            how="",
            text=text,
        )
    return None


def _same_reviewers(repo: Path, gates: list[str], *, cfg: Config | None = None) -> bool:
    """Can the first gate's reviewer pool and execution order serve every requested gate?"""
    cfg = cfg if cfg is not None else Config.load(repo)
    definitions = GD.load_gates(repo, cfg)
    revs, dispatch = RV.load_reviewers(repo), RV.ReviewerDispatch()
    routes = []
    for gate in gates:
        pool = dispatch.select(revs, gate, definitions.get(gate)).reviewers
        chain, rest, requested = reviewer_order(pool, gate, cfg)
        if requested is not None and not chain:
            return False  # Each gate needs its own unavailable reason.
        routes.append((pool, chain, rest))
    return all(route == routes[0] for route in routes)


def _changed_lines(cfg, st, args: dict[str, Any]) -> int:
    """Added plus removed lines of the diff a full review of ``args`` would send: lines
    inside a hunk only, so a content line that itself starts with `++` or `--` counts and a
    file header never does."""
    diff, _how = _run().diff_for(
        args["repo"], cfg, st, args["item"], args["base"],
        branch=args["branch"], called_from=args["called_from"],
    )  # fmt: skip
    n, in_hunk = 0, False
    for ln in diff.splitlines():
        if ln.startswith("diff --git "):
            in_hunk = False
        elif ln.startswith("@@"):
            in_hunk = True
        elif in_hunk and ln[:1] in ("+", "-"):
            n += 1
    return n


def _risky_files(cfg, st, args: dict[str, Any]) -> list[str]:
    """The high-risk files (`[review].risk_globs`) of the diff a full review of ``args`` would send,
    under their old and new names (operator, Q168f14431a: they always get two reviews)."""
    if not cfg.review.risk_globs:
        return []
    diff, _how = _run().diff_for(
        args["repo"], cfg, st, args["item"], args["base"],
        branch=args["branch"], called_from=args["called_from"],
    )  # fmt: skip
    names = {n for f in unidiff.files(diff) for n in (f.old, f.new) if n}
    globs = cfg.review.risk_globs
    return sorted(n for n in names if any(match(n, g, bare_any_depth=True) for g in globs))


def _any_out_of_rounds(cfg, it, gates: list[str], _args: dict[str, Any]) -> bool:
    """One gate is capped, so an ordinary call must review gate by gate.

    Budget checks never belong in this routing probe: evaluating them as a person could hide
    an     agent's capped sibling behind an in-budget first gate. The approved forced path has
    already chosen its deepest gate before this ordinary route is considered. An explicit
    warn policy permits the round, so it also permits the cheaper combined call.
    """

    if cfg.review.on_exceed == "warn":
        return False
    return _any_gate_over_cap(it, gates, cfg.review.max_rounds)


def _review_force_approved(cfg, st, item: str, gate: str, args, agent_id: str) -> bool:
    """True when ``args['approval']`` is a valid, unspent approval for ``item.gate``."""
    approval = str(args["approval"])
    if approval in ("", "request"):
        return False
    it = st.items.get(item)
    done = _rounds_used(it, gate) if it is not None else 0
    canon = Canon(
        verb="review.force",
        agent=agent_id,
        item=item,
        target=gate,
        args={"round": str(done + 1)},
        state=content_digest(f"{item}.{gate}:rounds={done}"),
    )
    row = asks_of(st).get(approval)
    level = CN.E.verified_level(row, cfg) if row is not None else 0
    return not CN._problem(row, canon, clock.now_utc().timestamp(), level, cfg)


def _combined_why(
    cfg, st, item: str, asked: list[str], args, lines: int, under: int, agent_id: str
) -> str:
    """Why a combined review is running (or pending approval) before any reviewer starts."""
    over_cap = _any_gate_over_cap(st.items.get(item), asked, cfg.review.max_rounds)
    if args["force"] and args["approval"] and over_cap and cfg.review.on_exceed != "warn":
        if not _review_force_approved(cfg, st, item, asked[0], args, agent_id):
            return f"{lines} changed line(s), pending approval for a forced round"
    if lines < under:
        return f"{lines} changed line(s), under [review].combined_under_lines = {under}"
    if over_cap and cfg.review.on_exceed == "warn":
        return f"{lines} changed line(s), past max_rounds ([review].on_exceed = warn)"
    return f"{lines} changed line(s) in an explicitly approved forced round"


def _review_combined(asked, args, lines: int, under: int, log, cfg) -> O.Outcome:
    say_out: list[str] = []

    def say(line: str) -> None:
        say_out.append(line)
        if args["on_progress"]:
            args["on_progress"](line)

    _l, _c, st = _load(args["repo"], args["agent"])
    item = args["item"]
    rid = secrets.token_hex(6)
    names = " and ".join(asked)
    intent = (args["intent"] or _run()._item_intent(st.items.get(item))).strip()
    intent += (
        f"\n\nCombined review (decision D-gate-economy 2): this ONE review is recorded for the "
        f"{names} gates, so apply each one's lens -- "
        + "; ".join(f"{g}: {_LENSES[g]}" for g in asked)
        + "."
    )
    why = _combined_why(cfg, st, item, asked, args, lines, under, log.agent_id)
    say(f"combined review {rid}: {why}, so one review stands for {names}")
    # A FULL round whatever `delta_default` or an approved forced `--delta` says: every gate
    # copies one record, whose coverage must therefore span all of their earlier findings.
    out = _run()._review_gate(
        **{
            **args,
            "gate": asked[0],
            "intent": intent,
            "full": True,
            "delta": False,
            "extra_evidence": {"review_id": rid, "combined_gates": asked},
        }
    )
    _l, _c, st = _load(args["repo"], args["agent"])
    rec = st.items[item].gates.get(asked[0]) if item in st.items else None
    gates = GD.load_gates(args["repo"], cfg)
    ran = rec is not None and (rec.evidence or {}).get("review_id") == rid
    if ran:
        for g in asked[1:]:
            ev = {**rec.evidence, **_rounds_for(st.items[item], g, rec.evidence)}
            # a copy of the first gate's record, its measurement included
            GD.record(
                log,
                cfg,
                item,
                g,
                rec.outcome,
                by=rec.by,
                reason=rec.reason,
                evidence=ev,
                gates=gates,
            )
            found = ev.get("chunk_findings")
            linked = _link_refuted(
                log, st.items.get(item), g, found if isinstance(found, list) else [], say
            )
            if linked:
                say(
                    f"recorded {item}.{g} = {rec.outcome} (the same combined review {rid}); "
                    f"auto-linked finding(s) {', '.join(linked)} to the item's refuted triage"
                )
                continue
            say(f"recorded {item}.{g} = {rec.outcome} (the same combined review {rid})")
    elif item and out.data.get("outcome") == "unavailable":
        # No review happened (no reviewer, an empty diff): each gate says so, not only the
        # first -- a gate that was asked for and shows nothing reads as never run.
        for g in asked[1:]:
            GD.record(log, cfg, item, g, "unavailable", reason=out.reason, gates=gates)
            say(f"recorded {item}.{g} = unavailable (the combined review {rid} could not run)")
    _l, _c, st = _load(args["repo"], args["agent"])
    if line := _charged_line(cfg, st.items.get(item), asked, rec if ran else None):
        say(line)
    data = {**out.data, "gates": asked, "review_id": rid}
    data["text"] = "\n".join([say_out[0], data.get("text", ""), *say_out[1:]]).strip()
    return O.Outcome(kind=out.kind, data=data, exit=out.exit, reason=out.reason)


def _charged_line(cfg, it, asked: list[str], rec) -> str:
    """What a combined review cost EACH gate (one 'rounds used' line cannot say which): a
    full round, unless it reached no reviewer or was the free retry of a partial one."""
    if it is None:
        return ""
    cap = cfg.review.max_rounds
    each = ", ".join(f"{g} {_rounds_used(it, g)}/{cap if cap > 0 else 'unlimited'}" for g in asked)
    ev = (rec.evidence or {}) if rec is not None else {}
    charged = ev.get("review_kind") == "full" and not ev.get("retry_of_partial")
    what = "one full round to each gate" if charged else "no round to any gate"
    return f"combined review charged {what}: rounds used now {each}"


def _rounds_for(it, gate: str, ev: dict[str, Any]) -> dict[str, Any]:
    """The round counts of ``gate``'s own record: the combined review is one more full
    round of each gate it stands for, and leaves each gate's delta count as it was."""
    counted = ev.get("review_kind") == "full" and not ev.get("retry_of_partial")
    done = _full_rounds(it, gate)
    out: dict[str, Any] = {
        "rounds": done + (1 if counted else 0),
        "delta_rounds": _delta_rounds(it, gate),
    }
    if counted:
        out["round"] = done + 1
    return out


def _review_each(asked: list[str], args: dict[str, Any], why: str = "") -> O.Outcome:
    """One review per gate, one after the other: the event log's read caches and its
    transaction guard are per process and unlocked, so two reviews in threads could fold
    an event twice or append outside the lock (why MCP offloads to a PROCESS). Each review
    already sends its chunks at once."""
    if why and args["on_progress"]:
        args["on_progress"](why)
    outs = [_run()._review_gate(**{**args, "gate": g}) for g in asked]
    worst = max(outs, key=lambda o: (o.exit != O.OK, o.exit))
    text = f"{why}\n\n" * bool(why) + "\n\n".join(
        f"== {g}\n{o.data.get('text', o.reason)}" for g, o in zip(asked, outs, strict=True)
    )
    data = {
        **worst.data,
        "gates": asked,
        "text": text,
        "by_gate": {g: o.data for g, o in zip(asked, outs, strict=True)},
    }
    return O.Outcome(kind="review", data=data, exit=worst.exit, reason=worst.reason)
