"""`ddflow roadmap review run | apply | rollback | list` (RR-apply, D-roadmap-review-modes).

What a review may CHANGE, and how it is undone:

* `run`      lints, checks (`services.roadmap_review.check`), then by `[roadmap].mode`: applies the
             allow-listed MECHANICAL findings in one atomic `batch.apply` under a snapshot (the
             audit event carries each changed item's before-state and digest) and files everything
             else as a PROPOSAL record. A run that cannot prove the queue is the one it planned
             from, or finds an item claimed, changes nothing there;
* `apply`    one proposal, only with the operator's approval (a person's `--yes --reason`, or an
             agent's `--approval ID`: a new verb `roadmap.apply` modelled on `plan.confirm`);
* `rollback` a run's changes put back exactly, refused when an item is no longer as the run left it;
* `list`     the runs, their rollback state, and the open proposals.

Every change is an ordinary logged event; the run's record is a `cadence.ran` event whose evidence
is read back by `services.roadmap_review.runs`.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.digest import content_digest
from ..core import defs as D
from ..core import outcome as O
from ..services import priority as PRI
from ..services.approvals import consume as CN
from ..services.approvals.canon import Canon
from ..services.identity import is_agent
from ..services.roadmap_review import apply as AP
from ..services.roadmap_review import check as K
from ..services.roadmap_review import classes as C
from ..services.roadmap_review import lint as L
from ..services.roadmap_review import proposals as PR
from ..services.roadmap_review import runs as RN
from ..services.roadmap_review import snapshot as S
from . import batch as B
from . import defs as DEFS
from . import roadmap_obsolete as RO
from ._base import _load

KIND = "roadmap.review"
VERB = "roadmap.apply"
#: How a proposal carries the change it would make, and what it names.
_CHANGE = re.compile(r"^Change: (\{.*\})\s*$", re.MULTILINE)
_IDS = re.compile(r"^Ids: (.*)$", re.MULTILINE)
_CLASS = re.compile(r"^Class: (\S+)\s*$", re.MULTILINE)


def check_findings(cfg, st, snap, findings) -> K.CheckReport:
    """`check` over ``findings`` with the project's allow-list, bands and open proposals."""
    return K.check(
        findings,
        snap,
        allowed=C.effective(cfg.roadmap.mechanical_classes),
        band=lambda iid, tags: PRI.kind_of(cfg, iid, tags),
        open_keys=PR.open_keys(st),
        max_per_kind=cfg.roadmap.max_proposals,
    )


def _run_id(agent_key: str, digest: str) -> str:
    """Time-ordered and unique: the digest also reads the nanosecond clock, so two runs over an
    unchanged queue in one second are two runs."""
    salt = content_digest(f"{agent_key}{digest}{CLOCK.wall_ns()}", length=6)
    return f"rv-{CLOCK.now_utc():%Y%m%d%H%M%S}-{salt}"


def _stage(items: dict[str, Any]) -> dict[str, Any]:
    """The part of a finding a plan reads."""
    return {"key": items["key"], "kind": items["kind"], "op": items.get("op")}


def _gather(cfg, st, repo: Path | None = None):
    """Lint and check the queue: ``(snap, scope, report, checked)``. With ``repo`` (the run)
    the baseline-red bugs are rechecked on the base too (proposals only, `roadmap_obsolete`)."""
    snap = S.snapshot(st)
    scope = S.scope(snap)
    report = L.lint_state(st, cfg)
    obsolete = RO.findings(repo, cfg, st, snap) if repo is not None else RO.OBS.Report()
    report.findings += obsolete.findings
    report.notes += obsolete.notes
    report.obsolete_cursor = obsolete.cursor
    if obsolete.findings:
        report.counts[RO.OBS.KIND] = len(obsolete.findings)
    checked = check_findings(cfg, st, snap, [f.as_dict() for f in report.findings])
    return snap, scope, report, checked


def _split(cfg, checked: K.CheckReport) -> tuple[list[dict], list[dict]]:
    """``(mechanical to apply, proposals to file)``: in `propose` mode nothing is mechanical."""
    mech = [f for f in checked.accepted if f["class"] == C.CLS_MECHANICAL]
    props = [f for f in checked.accepted if f["class"] == C.CLS_PROPOSAL]
    if cfg.roadmap.mode == "propose":
        props += [{**f, "class": C.CLS_PROPOSAL} for f in mech]
        mech = []
    order = {k: n for n, k in enumerate(C.MECHANICAL)}
    mech.sort(key=lambda f: (order.get(f["kind"], 99), f["ids"]))
    return mech, props


def _plan_mechanical(cfg, st, snap, scope, mech, run_id) -> AP.Plan:
    """The plan for the first `[roadmap].max_mechanical` mechanical findings. The lint's wave tags
    are exact for the queue AFTER the dependency fixes: an exact duplicate has the needs and the
    parent of its survivor, so re-pointing its dependents moves no wave (a duplicate with open
    children is not abandoned, `apply._abandon_problem`)."""
    return AP.plan_ops(
        [_stage(f) for f in mech[: cfg.roadmap.max_mechanical]],
        snap,
        abandon_reason=lambda dup, keep: f"exact duplicate of {keep} (roadmap review {run_id})",
    )


# -- run ------------------------------------------------------------------------------------


def run(repo: Path, args: dict[str, Any], agent: str = "") -> O.Outcome:
    _log, cfg, st = _load(repo, agent)
    dry = bool(args.get("dry_run"))
    if cfg.roadmap.mode == "off":
        return O.nothing(KIND, "roadmap review is off ([roadmap].mode = off)", action="run")
    snap, scope, report, checked = _gather(cfg, st, repo)
    if not report.items:
        return O.nothing(KIND, "no live work to review", action="run")
    mech, found = _split(cfg, checked)
    props, known = _partition(st, found)
    qd = S.graph_digest(snap)
    run_id = _run_id(agent, qd)
    plan = _plan_mechanical(cfg, st, snap, scope, mech, run_id)
    data = _run_data(run_id, cfg, report, checked, mech, props, plan)
    data["dry_run"], data["proposals_known"] = dry, len(known)
    data["obsolete_cursor"] = getattr(report, "obsolete_cursor", "")
    if dry:
        return O.Outcome(kind=KIND, data=data, exit=O.OK, reason=_run_reason(data, dry=True))
    if not plan.empty:
        out = _apply_plan(repo, cfg, agent, run_id, plan, qd, snap, "mechanical run")
        if out.exit != O.OK:
            return O.Outcome(
                kind=KIND,
                data={**data, "applied_now": False},
                exit=out.exit,
                reason=f"nothing applied: {out.reason}",
            )
    data["proposals_filed"] = _file_proposals(repo, props, agent)
    _record_pass(repo, agent, run_id, data)
    return O.Outcome(kind=KIND, data=data, exit=O.OK, reason=_run_reason(data, dry=False))


def _run_data(run_id, cfg, report, checked, mech, props, plan: AP.Plan) -> dict[str, Any]:
    by = Counter(f["kind"] for f in mech)
    return {
        "action": "run",
        "run": run_id,
        "mode": cfg.roadmap.mode,
        "items": report.items,
        "mechanical": dict(by),
        "applied": plan.changes,
        "abandoned": plan.abandoned,
        "applied_findings": len(plan.applied),
        "deferred": max(0, len(mech) - len(plan.applied) - len(plan.skipped)),
        "skipped": [*checked.skipped, *plan.skipped],
        "proposals": [
            {"key": f["key"], "kind": f["kind"], "ids": f["ids"], "detail": f["detail"]}
            for f in props
        ],
        "dropped": checked.dropped,
        "problems": [p.as_dict() for p in checked.problems],
        "notes": list(report.notes),
    }


def _run_reason(d: dict[str, Any], *, dry: bool) -> str:
    verb = "would apply" if dry else "applied"
    filed = len(d["proposals"]) if dry else len(d.get("proposals_filed", []))
    return (
        f"{d['run']} ({d['mode']}): {verb} {d['applied_findings']} mechanical finding(s) "
        f"on {len(d['applied'])} item(s) and {len(d['abandoned'])} duplicate(s); "
        f"{'would file' if dry else 'filed'} {filed} proposal(s); "
        f"{d['deferred']} left for the next run, {len(d['skipped'])} skipped, "
        f"{len(d['problems'])} refused by the check"
    )


def _guard(plan: AP.Plan, snap_now) -> None:
    """Refuse under the lock when an item the plan touches is claimed now."""
    held = [i for i in plan.touched if i in snap_now and snap_now[i].get("claimed")]
    if held:
        raise AP.Changed(f"{', '.join(held)} is claimed or has a branch now")


def _apply_plan(repo, cfg, agent, run_id, plan: AP.Plan, qd, snap, label, proposal="") -> O.Outcome:
    planned = S.digests(snap, plan.touched)
    entries = [dict(e) for e in plan.entries]

    def derive(state):
        now = S.snapshot(state)
        if S.graph_digest(now) != qd or S.digests(now, plan.touched) != planned:
            raise AP.Changed("the queue changed while the review was planned: run it again")
        _guard(plan, now)
        return entries

    def audit(state, result):
        ev = {"run": run_id, "mode": cfg.roadmap.mode, "label": label, **AP.evidence(plan, snap)}
        if proposal:
            ev["proposal"] = proposal
        text = f"{len(plan.entries)} item(s) changed, {len(plan.abandon)} abandoned"
        return [("cadence.ran", RN.APPLY, {"result": text, "evidence": ev})]

    try:
        return B.apply(
            repo,
            derive,
            abandon=dict(plan.abandon),
            agent=agent,
            kind="roadmap.review.apply",
            alongside=audit,
            alongside_first=True,  # a torn log then holds an audit of a change not made, never the reverse
        )
    except AP.Changed as exc:
        return O.refused(KIND, str(exc))


# -- proposals ------------------------------------------------------------------------------


def _title(f: dict[str, Any]) -> str:
    return f"{f['kind']}: {f['detail']}"[:200]


def _body(f: dict[str, Any]) -> str:
    lines = [f["detail"], ""]
    if f.get("evidence"):
        lines += [f"Evidence: {f['evidence']}"]
    lines += [f"Ids: {' '.join(f['ids'])}", f"Class: {f['kind']}"]
    if f.get("op"):
        lines += [f"Change: {json.dumps(f['op'], sort_keys=True)}"]
    return "\n".join(lines)


def _partition(st, props) -> tuple[list[dict], list[dict]]:
    """``(to file, already known)``: a proposal already decided (accepted or rejected) or still open
    is not filed again; an expired one is brought back."""
    new, known = [], []
    for f in props:
        held = st.defs.get(D.key(PR.KIND, f"RRP-{f['key']}"))
        live = held is not None and held.live and held.fields.get("state", "open") != "expired"
        (known if live else new).append(f)
    return new, known


def _file_proposals(repo, props, agent) -> list[str]:
    """File each proposal as a record of the `proposal` kind, id ``RRP-<key>``; the ids filed."""
    filed: list[str] = []
    for f in props:
        pid = f"RRP-{f['key']}"
        fields = {
            "title": _title(f),
            "type": "task",
            "state": "open",
            "body": _body(f),
            "target": f["ids"][0],
            "tags": ["roadmap-review", f["kind"], f"{PR.KEY_TAG}{f['key']}"],
        }
        out = DEFS.def_record_unchecked(repo, PR.KIND, pid, fields, agent=agent)
        if out.exit == O.OK:
            filed.append(pid)
    return filed


def _record_pass(repo, agent, run_id, data) -> None:
    log, _cfg, _st = _load(repo, agent)
    evidence = {
        "run": run_id,
        "mode": data["mode"],
        "applied_findings": data["applied_findings"],
        "items_changed": len(data["applied"]),
        "abandoned": [a["id"] for a in data["abandoned"]],
        "proposals_filed": data["proposals_filed"],
        "deferred": data["deferred"],
        "obsolete_cursor": data.get("obsolete_cursor", ""),
    }
    log.append(
        "cadence.ran", RN.PASS, {"result": _run_reason(data, dry=False), "evidence": evidence}
    )


# -- apply one proposal ---------------------------------------------------------------------


def _consent(log, cfg, agent, approval, yes, reason, pid, state) -> tuple[bool, str, str]:
    """``(ok, refusal, reason to record)``: a person at a terminal consents with `--yes --reason`;
    an agent only with a person's approval (no relayed consent for this verb)."""
    if not is_agent(agent, False):
        ok = bool(yes and reason.strip())
        return ok, "" if ok else 'confirm with --yes --reason "<why>"', reason
    canon = Canon(verb=VERB, agent=log.agent_id, item=pid, state=state)
    d = CN.operator_gate(log, cfg, canon, approval_id=approval, reason=reason)
    if not d.ok:
        return False, d.message, ""
    s = d.stamp
    return True, "", f"approval {s['ask']} by {s['approved_by']} via {s['via']} (L{s['level']})"


def _proposal(st, pid: str) -> tuple[dict[str, Any], str, str] | str:
    """``(finding, key, body)`` of the open proposal ``pid``, or why it cannot be applied."""
    rec = st.defs.get(D.key(PR.KIND, pid))
    key = PR.key_of_tags(rec.fields.get("tags")) if rec is not None and rec.live else ""
    if not key:
        return f"{pid} is not an open roadmap review proposal"
    if rec.fields.get("state", "open") != "open":
        return f"{pid} is {rec.fields.get('state')}: only an open proposal applies"
    body = str(rec.fields.get("body", ""))
    m, ids, cls = _CHANGE.search(body), _IDS.search(body), _CLASS.search(body)
    if m is None or ids is None or cls is None:
        return f"{pid} carries no change to apply: do it by hand, then reject it"
    try:
        op = json.loads(m.group(1))
    except ValueError:
        return f"{pid}'s recorded change is not valid JSON (edited by hand?): reject it"
    return (
        {"kind": cls.group(1), "ids": ids.group(1).split(), "class": "proposal", "op": op},
        key,
        body,
    )


def apply_proposal(repo: Path, args: dict[str, Any], agent: str = "") -> O.Outcome:
    pid = str(args.get("id") or "")
    if not pid:
        return O.failed(KIND, "apply needs a proposal id (`ddflow roadmap review list`)")
    log, cfg, st = _load(repo, agent)
    found = _proposal(st, pid)
    if isinstance(found, str):
        return O.refused(KIND, found, id=pid)
    finding, key, body = found
    op = finding["op"]
    snap = S.snapshot(st)
    chk = K.check([finding], snap, allowed=(), band=lambda i, t: PRI.kind_of(cfg, i, t))
    if not chk.clean:
        why = "; ".join(f"{p.code}: {p.message}" for p in chk.problems)
        return O.refused(KIND, f"{pid} no longer applies: {why}", id=pid)
    f = AP.op_of(finding["kind"], finding["ids"], op)
    run_id = _run_id(agent, key)
    plan = AP.plan_ops(
        [f], snap, abandon_reason=lambda dup, keep: f"approved proposal {pid}: duplicate of {keep}"
    )
    if plan.skipped:
        return O.refused(KIND, f"{pid} cannot be applied now: {plan.skipped[0]['why']}", id=pid)
    data = {"action": "apply", "run": run_id, "id": pid, "applied": plan.changes,
            "abandoned": plan.abandoned, "dry_run": bool(args.get("dry_run"))}  # fmt: skip
    if args.get("dry_run"):
        return O.Outcome(kind=KIND, data=data, exit=O.OK, reason=f"{pid}: would change "
                         f"{len(plan.changes)} item(s) and abandon {len(plan.abandoned)}")  # fmt: skip
    state = content_digest(json.dumps([pid, body, S.digests(snap, plan.touched)], sort_keys=True))
    ok, why, recorded = _consent(
        log, cfg, agent, str(args.get("approval") or ""), bool(args.get("yes")),
        str(args.get("reason") or ""), pid, state,
    )  # fmt: skip
    if not ok:
        return O.refused(KIND, f"{pid} changes the queue and waits for the operator: {why}", id=pid)
    out = _apply_plan(repo, cfg, agent, run_id, plan, S.graph_digest(snap), snap,
                      f"approved proposal: {recorded}", proposal=pid)  # fmt: skip
    if out.exit != O.OK:
        return O.Outcome(kind=KIND, data=data, exit=out.exit, reason=f"{pid}: {out.reason}")
    DEFS.def_update(repo, PR.KIND, pid, {"state": "accepted"}, agent=agent)
    return O.Outcome(kind=KIND, data=data, exit=O.OK,
                     reason=f"{pid} applied as {run_id} (`rollback {run_id}` undoes it)")  # fmt: skip


# -- rollback and list ----------------------------------------------------------------------


def rollback(repo: Path, args: dict[str, Any], agent: str = "") -> O.Outcome:
    run_id = str(args.get("id") or "")
    if not run_id:
        return O.failed(KIND, "rollback needs a run id (`ddflow roadmap review list`)")
    _log, _cfg, st = _load(repo, agent)
    rec = RN.find(st, run_id)
    if rec is None:
        return O.refused(KIND, f"no roadmap review run {run_id!r} changed the queue", run=run_id)
    if run_id in RN.rolled_back(st):
        return O.nothing(KIND, f"{run_id} was already rolled back", run=run_id)
    plan = AP.rollback_plan(rec["evidence"], S.snapshot(st))
    if plan.changed:
        return O.refused(
            KIND,
            f"cannot roll back {run_id}: changed since the run: {', '.join(plan.changed)}",
            run=run_id,
            changed=plan.changed,
        )
    data = {"action": "rollback", "run": run_id, "restored": [e["id"] for e in plan.entries],
            "reopened": plan.reopen, "dry_run": bool(args.get("dry_run"))}  # fmt: skip
    if args.get("dry_run"):
        return O.Outcome(kind=KIND, data=data, exit=O.OK,
                         reason=f"{run_id}: would restore {len(plan.entries)} item(s) and reopen {len(plan.reopen)}")  # fmt: skip
    return _roll(repo, agent, run_id, rec, plan, data)


def _roll(repo, agent, run_id, rec, plan: AP.Rollback, data) -> O.Outcome:
    entries = [dict(e) for e in plan.entries]

    def derive(state):
        again = AP.rollback_plan(rec["evidence"], S.snapshot(state))
        if again.changed:
            raise AP.Changed(f"changed since the run: {', '.join(again.changed)}")
        return entries

    def audit(state, result):
        events = [
            ("item.reopened", i, {"reason": f"undo of roadmap review {run_id}"})
            for i in plan.reopen
        ]
        ev = {"undid": run_id, "restored": data["restored"], "reopened": plan.reopen}
        return [
            *events,
            ("cadence.ran", RN.ROLLBACK, {"result": f"undid {run_id}", "evidence": ev}),
        ]

    try:
        out = B.apply(repo, derive, agent=agent, kind="roadmap.review.rollback", alongside=audit)
    except AP.Changed as exc:
        return O.refused(KIND, f"cannot roll back {run_id}: {exc}", run=run_id)
    if out.exit != O.OK:
        return O.Outcome(kind=KIND, data=data, exit=out.exit, reason=out.reason)
    return O.Outcome(kind=KIND, data=data, exit=O.OK,
                     reason=f"{run_id} rolled back: {len(plan.entries)} item(s) restored, "
                            f"{len(plan.reopen)} reopened")  # fmt: skip


def list_runs(repo: Path, args: dict[str, Any], agent: str = "") -> O.Outcome:
    _log, _cfg, st = _load(repo, agent)
    undone = RN.rolled_back(st)
    rows = [
        {"run": r["run"], "subject": r["subject"], "at": r["at"], "by": r["by"],
         "result": r["result"], "rolled_back": r["run"] in undone}
        for r in RN.runs(st) if r["run"] or r["subject"] == RN.ROLLBACK
    ]  # fmt: skip
    open_props = sorted(
        (rec.id, rec.fields.get("title", ""))
        for rec in st.defs.values()
        if rec.kind == PR.KIND and rec.live and PR.key_of_tags(rec.fields.get("tags"))
        and rec.fields.get("state", "open") == "open"
    )  # fmt: skip
    data = {
        "action": "list",
        "runs": rows,
        "open_proposals": [{"id": i, "title": t} for i, t in open_props],
    }
    return O.Outcome(
        kind=KIND, data=data, exit=O.OK,
        reason=f"{len(rows)} recorded run(s), {len(open_props)} open proposal(s)",
    )  # fmt: skip
