"""`ddflow correct` on many records at once: one approval request for the list (Bd8af49e843).

The same field of every named record is replaced by the same value, for the same reason. The
permission model is the single form's (`record_correct._permission`, D-correction-permissions-2):
a person corrects directly; an agent corrects directly when every record is its own or on an
item it holds; otherwise the WHOLE list goes to the operator as ONE request whose question
shows each record with its old and its new value (`services/correct_batch`). The answer is
spent per record, and a record that changed since the request is skipped and named.

A batch is refused whole when any of it cannot be a correction (an unknown record, a field the
kind does not have, an id named twice): a partly applied list is not what anyone asked for.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..core.handlers import record_update as RU
from ..core.handlers.asks import asks_of
from ..services import correct_batch as CB
from ..services.approvals import consume as CN
from . import _base
from . import record_correct as RC

VERB = RC.VERB
NEAREST = "ddflow correct --ids ID --ids ID --field NAME --text TEXT --reason WHY"

#: One record of the batch: its row, the event's fields, whether the operator must approve,
#: and whether it holds the new value already.
_Target = tuple[CB.Row, dict[str, Any], bool, bool]


class _ReadOnce:
    """The log as the permission rule reads it (who recorded a record), read ONCE for the whole
    list: a read of every shard per record would cost a batch its bound times over."""

    def __init__(self, log: Any) -> None:
        self.agent_id = log.agent_id
        self._events = log.read_all()

    def read_all(self) -> Any:
        return self._events


def _check_list(rc: Any, ids: Sequence[str], secret: bool) -> O.Outcome | None:
    if secret:
        return O.failed(
            VERB,
            "a batch shows each record's old and new value to the operator, so it cannot hold "
            "a secret: correct a possible secret one record at a time "
            f"({RC.NEAREST} --secret).",
        )
    if not ids:
        return O.failed(VERB, f"name the records to correct. {NEAREST}")
    # The bound FIRST: nothing below may cost more than the largest batch allowed.
    if len(ids) > rc.correct_batch_max:
        return O.failed(
            VERB,
            f"{len(ids)} records; at most {rc.correct_batch_max} in one batch "
            f"([records].correct_batch_max). Split the list. {NEAREST}",
        )
    twice = sorted(i for i, n in Counter(ids).items() if n > 1)
    if twice:
        return O.failed(VERB, f"{', '.join(twice)} named twice: name each record once. {NEAREST}")
    return None


def _targets(
    loaded: tuple[Any, Any, Any],
    ids: Sequence[str],
    field: str,
    text: Any,
    *,
    reason: str,
    kind: str,
    agent: str,
    evidence: Mapping[str, str],
) -> tuple[list[_Target], O.Outcome | None]:
    """Every record as (row, fields, operator needed, holds the new value), or the refusal of
    the whole batch."""
    log, cfg, st = loaded
    once = _ReadOnce(log)
    clip = cfg.approvals.reason_chars
    out: list[_Target] = []
    for rid in ids:
        k, refusal = RC._resolve_kind(st, rid, kind)
        if refusal is not None:
            return [], refusal
        new, refusal = RC._new_values(k, {field: text})
        if refusal is not None:
            return [], O.failed(VERB, f"{rid}: {refusal.reason}")
        new, refusal = RC._validate_new_sha(log.root, k, new)
        if refusal is not None:
            return [], O.failed(VERB, f"{rid}: {refusal.reason}")
        if len(str(evidence.get(rid, ""))) > cfg.records.correct_reason_max_chars:
            return [], O.failed(
                VERB,
                f"{rid}: the evidence is longer than {cfg.records.correct_reason_max_chars} "
                "characters ([records].correct_reason_max_chars): name the source, do not paste it.",
            )
        (name,) = new
        value = getattr(RU._record_of(st, k, rid), name, "")
        same = CB.whole(value) == CB.whole(new[name])
        stamp, _ = RC._permission(
            (once, cfg, st), k, rid, new,
            reason=reason, secret=False, approval="", agent=agent,
            operator=lambda: ({"operator": True}, None),
        )  # fmt: skip
        row = CB.Row(k, rid, name, CB.held(value, clip), str(evidence.get(rid, "")))
        out.append((row, new, bool(stamp.get("operator")), same))
    values = {CB.whole(next(iter(new.values()))) for _row, new, _op, _same in out}
    if len(values) > 1:
        return [], O.failed(
            VERB,
            f"the records are of kinds that read {field!r} differently, so one text is not one "
            f"value for all of them: correct each kind in its own batch. {NEAREST}",
        )
    return out, None


def _skip(rid: str, why: str) -> dict[str, str]:
    return {"id": rid, "why": why}


def _result(corrected: list[str], skipped: list[dict[str, str]], reason: str, **more: Any):
    """The outcome of a batch that ran: what was corrected and every record left alone."""
    data = {"corrected": corrected, "skipped": skipped, "why": reason, **more}
    if corrected:
        return O.ok(VERB, **data, old_text_in_log=True, follow_ups=RC.FOLLOW_UPS)
    names = "; ".join(f"{s['id']} ({s['why']})" for s in skipped)
    return O.nothing(VERB, f"nothing corrected; skipped: {names}", **data)


def _request(loaded, todo: list[_Target], field: str, reason: str, approval: str) -> O.Outcome:
    log, cfg, st = loaded
    me = log.agent_id
    if approval != CN.REQUEST:
        return O.refused(
            VERB,
            f"refusing: {sum(t[2] for t in todo)} of these {len(todo)} record(s) were "
            "recorded by another agent and are on items you do not hold: only the operator "
            f"corrects them. Re-run with `--approval {CN.REQUEST}`: ONE request for the whole "
            f"list comes back and the operator answers it in chat. Nearest verb: {NEAREST}.",
        )
    batch = CB.Batch(
        field,
        next(iter(todo[0][1].values())),
        tuple(t[0] for t in todo),
        cfg.approvals.reason_chars,
    )
    filed = CB.file(log, cfg, st, me, batch, reason)
    return O.refused(
        VERB,
        "refusing: "
        + CB.route(log, cfg, filed, me, batch, reason)
        + f" The one request lists all {len(todo)} record(s); re-run this same command with "
        f"--approval {filed.id} once it is answered.",
        approval=filed.id,
        # The whole list, whatever the question shows of it: a caller with no terminal (MCP)
        # has every record with its old and new value in this reply, and asking again
        # returns the same waiting request.
        records=[
            {"id": r.id, "kind": r.kind, "old": r.old, "new": CB.whole(batch.new)}
            for r in batch.rows
        ],
    )


def _within(st: Any, batch: CB.Batch, ids: Sequence[str], field: str, text: Any):
    """(ids the request lists, ids that need nothing, why this call is not the request's).

    The list is the REQUEST's, not a fresh resolution of the ids: a record removed since the
    request must reach the plan and be named as skipped, not fail the run for the records
    still there. An id the request does not list is in the way only when it does not hold the
    new value already (a request never lists a record that needs no change)."""
    listed = batch.by_id()
    want = CB.whole(batch.new)
    kind = batch.rows[0].kind if batch.rows else ""
    new, refusal = RC._new_values(kind, {field: text}) if kind else ({}, None)
    if batch.field != field or refusal is not None or [CB.whole(v) for v in new.values()] != [want]:
        return [], [], "is of another field or value"
    unlisted, extra = [], []
    for rid in (i for i in ids if i not in listed):
        held = [
            k
            for k in RC._kinds_of(st, rid)
            if CB.whole(getattr(RU._record_of(st, k, rid), RC._field_name(k, field), "")) == want
        ]
        (unlisted if held else extra).append(rid)
    if extra:
        return [], [], f"does not list {', '.join(extra)}"
    return [i for i in ids if i in listed], unlisted, ""


def _plan_of(rc: Any, batch: CB.Batch, ids: Sequence[str], reason: str, skipped: list) -> CB.Plan:
    """The plan `spend_each` runs under the lock: each listed record against the state read
    THERE, corrected only when it still holds what the question showed; the rest go to
    ``skipped`` with why."""
    listed = batch.by_id()

    def why_not(rec: Any, row: CB.Row) -> str:
        if rec is None:
            return f"no {row.kind} {row.id} any more"
        now = getattr(rec, row.name, "")
        if CB.whole(now) == CB.whole(batch.new):
            return "already holds the new value"
        if CB.held(now, batch.clip) != row.old:
            return "changed since the request: the operator approved another value"
        return ""

    def plan(state: Any, stamp: dict[str, Any]) -> list[CB.Effect]:
        skipped.clear()
        effects: list[CB.Effect] = []
        for rid in ids:
            row = listed[rid]
            if why := why_not(RU._record_of(state, row.kind, rid), row):
                skipped.append(_skip(rid, why))
                continue
            fields = {row.name: batch.new}
            effects.append(
                (rid, RC.event_data(rc, row.kind, fields, reason, stamp={"approval": stamp}))
            )
        return effects

    return plan


def _spend(loaded, ids: Sequence[str], spec: tuple[str, Any, str], ask_id: str):
    """Correct ``ids`` on the approval ``ask_id``: each against the state read under the lock.
    ``spec`` is (field, new text, reason)."""
    log, cfg, st = loaded
    field, text, reason = spec
    batch = CB.stored(asks_of(st).get(ask_id))
    if batch is None:
        return O.refused(
            VERB,
            f"refusing: {ask_id} is not a batch correction request. File one with "
            f"`--approval {CN.REQUEST}`. Nearest verb: {NEAREST}.",
        )
    ids, unlisted, what = _within(st, batch, ids, field, text)
    if what:
        return O.refused(
            VERB,
            f"refusing: {ask_id} {what}: an approval is of the list and the value the "
            f"operator read. Request a new approval (`--approval {CN.REQUEST}`).",
            approval=ask_id,
        )
    skipped: list[dict[str, str]] = []
    canon = CB.canon_of(log.agent_id, batch, reason)
    plan = _plan_of(cfg.records, batch, ids, reason, skipped)
    decided, done, left = CB.spend_each(log, cfg, canon, ask_id, plan)
    if not decided.ok:
        return O.refused(VERB, decided.message, approval=ask_id)
    named = {s["id"] for s in skipped}
    skipped += [
        _skip(rid, "the approval has no use left")
        for rid in ids
        if rid not in done and rid not in named
    ]
    skipped += [_skip(rid, "already holds the new value") for rid in unlisted]
    return _result(done, skipped, reason, approval=ask_id, uses_left=left)


def correct_batch(
    repo: Path,
    ids: Sequence[str],
    *,
    field: str,
    text: Any,
    reason: str,
    kind: str = "",
    secret: bool = False,
    approval: str = "",
    agent: str = "",
    evidence: Mapping[str, str] | None = None,
) -> O.Outcome:
    """Replace ``field`` of every record in ``ids`` by ``text``; see the module docstring."""
    loaded = _base._load(repo, agent)
    log, cfg, _st = loaded
    rc = cfg.records
    reason = (reason or "").strip()
    fields = {field: text} if field else {}
    if (refusal := RC._check_request(rc, reason, fields)) is not None:
        return refusal
    if (refusal := _check_list(rc, ids, secret)) is not None:
        return refusal
    if approval and approval != CN.REQUEST:
        return _spend(loaded, ids, (field, text, reason), approval)
    targets, refusal = _targets(
        loaded, ids, field, text, reason=reason, kind=kind, agent=agent, evidence=evidence or {}
    )
    if refusal is not None:
        return refusal
    same = [_skip(t[0].id, "already holds the new value") for t in targets if t[3]]
    todo = [t for t in targets if not t[3]]
    if not todo:
        return _result([], same, reason)
    if any(t[2] for t in todo):
        return _request(loaded, todo, field, reason, approval)
    log.append_many([(RU.KIND, t[0].id, RC.event_data(rc, t[0].kind, t[1], reason)) for t in todo])
    return _result([t[0].id for t in todo], same, reason)


def batch_show(repo: Path, ask_id: str, *, agent: str = "") -> O.Outcome:
    """Every record of the batch request ``ask_id``: the value the question showed, the value
    it would get and the value it holds now. Read-only: what a question that shows only a part
    of a long list points at."""
    _log, _cfg, st = _base._load(repo, agent)
    row = asks_of(st).get(ask_id)
    batch = CB.stored(row)
    if batch is None:
        return O.failed(
            VERB, f"{ask_id} is not a batch correction request. Nearest verb: {NEAREST}."
        )
    new = CB.whole(batch.new)
    records = []
    for r in sorted(batch.rows, key=lambda r: (r.kind, r.id)):
        rec = RU._record_of(st, r.kind, r.id)
        value = getattr(rec, r.name, "") if rec is not None else ""
        now = CB.held(value, batch.clip)
        state = (
            "gone" if rec is None
            else "corrected" if CB.whole(value) == new
            else "waiting" if now == r.old
            else "changed"
        )  # fmt: skip
        records.append(
            {"id": r.id, "kind": r.kind, "old": r.old, "new": new, "now": now, "state": state,
             "evidence": r.evidence}
        )  # fmt: skip
    return O.ok(
        VERB,
        approval=ask_id,
        field=batch.field,
        request_state=row["state"],
        uses_left=max(row["uses"] - row["used"], 0),
        records=records,
    )
