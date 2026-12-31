"""What happened while the operator was away (AWY-digest): the time a window covered, and from it what was
shipped, what was decided without them and by what, and what is not done.

Pure: state, events, settings and times in, `Part`s out. An empty part and one that could not be read are
different things, and `api/reporting/digest_away` keeps them apart. A check that is `partial`,
`unavailable` or `skipped` proves nothing, also when the item was completed over it."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from ...config import Config
from ...core import clock
from ...core.events import Event
from ...core.handlers.asks import ANSWERED, APPROVED, PENDING, asks_of, status
from ...core.model import DONE, Item, State
from ...core.records.gates import COVERAGE_GAP_OUTCOMES, GateOutcome
from ...core.records.items import WORK_KINDS
from .. import logblobs as LB
from ..approvals import policy as PO
from ..ask import engine as E
from ..digest.entry import clip
from ..gates import deferred_outcome as DO
from . import times as TM
from . import window as AW

#: What this report cannot show yet, and the items that bring it.
NOT_SHOWN = (
    "alerts sent to you while you are away (OD-sinks, AW-sinks)",
    "decisions taken by their default (AWY-provisional)",
    "this report as a file (OD-export)",
)
_MERGES = ("worktree.merged", "pr.merged", "merge.reconciled")
_UNPROVEN = (GateOutcome.FAILED.value, *COVERAGE_GAP_OUTCOMES)
_DAY_S = timedelta(days=1).total_seconds()
#: A repeated window is looked for this many days back: any weekday comes within a week.
_DAYS_BACK = len(TM.DAYS) + 1
#: The longest quoted title or reason: they are somebody's words, and the data has them whole.
QUOTE = 90
#: The gates main's whole run answers.
TEST_GATES = ("ci", "unit_tests")
SHA_SHOWN = 12

#: How each gated act is taken back. `ID` stands for the item or the thing it named.
UNDO: dict[str, str] = {
    "gate.skip.failed_review": "run the gate again: `ddflow gate run ID <gate>` or `ddflow review ID`",
    "approve.partial": "run the gate again: `ddflow gate run ID <gate>`",
    "lanes.auth_consent": "`ddflow lanes approve revoke-auth:<harness>`",
    "lanes.auth_revoke": "`ddflow lanes approve auth:<harness>`",
    "lanes.plugin_consent": "`ddflow lanes approve revoke-plugin:<harness>`",
    "lanes.plugin_revoke": "`ddflow lanes approve plugin:<harness>`",
    "lanes.project_plugin_consent": "`ddflow lanes approve revoke-project-plugin:<harness>`",
    "lanes.project_plugin_revoke": "`ddflow lanes approve project-plugin:<harness>`",
    "reviewers.approve": "remove the reviewer from the reviewers file",
    "reviewers.approve_command": "remove the reviewer from the reviewers file",
    "config.reviewer_command": "remove the reviewer from the reviewers file",
    "config.set": "set the old value again: `ddflow config <key> <value>`",
    "agent-settings.write": "write the old file again",
    "export.unlock": "`ddflow export disable <doc>`",
    "export.machine": "`ddflow export disable <doc> --local`",
    "pins.regenerate": "revert the commit that re-recorded the files",
    "claim.force": "`ddflow release ID`",
    "release.force": "`ddflow claim ID`",
    "complete.force": "run what was not proven, and file a bug for what it shows",
    "record.correct": "`ddflow correct ID` with the old text",
    "review.force": "nothing to take back: one more review was run",
}
#: What no command takes back: work, a file, a record or a secret that is gone or out, or a permission or
#: a state that only a change by hand would undo.
LASTING = frozenset(
    {
        "channel.consent", "chore.approve", "grant.add", "lanes.approve_template", "phase.complete",
        "cleanup.force", "merge.force", "export.force", "export.ack", "history.accept",
        "session.redact", "token.manage", "upgrade.self", "plan.confirm", "roadmap.apply",
        "skew.override",
    }
)  # fmt: skip


@dataclass(frozen=True)
class Period:
    start: float
    end: float
    window: AW.Window | None = None
    #: How it came to its end, or that it did not yet.
    over: str = ""
    #: The end is this moment, which belongs to it; the end of a window that is over does not.
    going_on: bool = False

    def holds(self, ts: str) -> bool:
        """Is the recorded time ``ts`` inside? An unreadable one is not."""
        at = clock.epoch(ts, default=-1.0) if ts else -1.0
        return self.start <= at < self.end or (self.going_on and at == self.end)


@dataclass(frozen=True)
class Part:
    lines: list[str] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


def short(text: str) -> str:
    """Recorded words on part of a line."""
    return text if len(text) <= QUOTE else text[: QUOTE - 3] + "..."


def lasting(verb: str) -> bool:
    """Can nothing take ``verb`` back? A verb nobody classified counts as one that lasts."""
    return verb in LASTING or verb not in UNDO


# --- the time it covers ----------------------------------------------------------------------------


def _begun(w: AW.Window, now: float) -> tuple[float, float] | None:
    """The last time ``w`` was in force, begun by ``now``."""
    for back in range(_DAYS_BACK + 1):
        times = AW.span(w.plan, now - back * _DAY_S)
        if times is not None and (start := max(times[0], w.answered)) <= now and start < times[1]:
            return start, times[1]
        if w.plan["repeat"] is None:
            start, end = max(clock.epoch(w.plan["start"]), w.answered), clock.epoch(w.plan["end"])
            return (start, end) if start <= now and start < end else None
    return None


def last_period(state: State, cfg: Config, now: float) -> Period | None:
    """The last window that was in force by ``now``, whether it is still open, over, or was ended early.
    None when there was none, or its answer cannot be shown any more."""
    closed = [r for r in AW.away_of(state)["closed"] if clock.epoch(r["at"]) <= now]
    for shut in [None, *reversed(closed)]:
        upto = clock.epoch(shut["at"]) if shut else now
        w = AW.current(state, cfg, at=upto if shut is None else upto - 0.001)
        times = _begun(w, upto) if w is not None else None
        if w is None or times is None:
            continue
        if shut is not None and upto < times[1]:
            why = f": {shut['why']}" if shut["why"] else ""
            return Period(times[0], upto, w, f"ended early by {shut['by']}{why}")
        if times[1] > now:
            return Period(
                times[0],
                now,
                w,
                f"still open, until {AW.shown_at(w.plan, times[1])}",
                going_on=True,
            )
        return Period(*times, w, "ended as planned")
    return None


# --- the parts -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Checks:
    """What the checks of an item prove. ``waits``: left to main's whole run, which settles them when it
    passes (`cirun_deferred.record_deferred_outcome`), on a completed item too. ``proven``: the commit
    of the whole run that did. ``nothing``: every other gate whose record proves nothing."""

    nothing: dict[str, str]
    waits: list[str]
    proven: str = ""

    def text(self) -> str:
        said = []
        if self.nothing:
            said.append("not proven: " + ", ".join(f"{g} ({o})" for g, o in self.nothing.items()))
        if self.waits:
            said.append(f"waits for main's whole run: {', '.join(self.waits)}")
        if self.proven:
            said.append(f"proven by main's whole run {self.proven}")
        return "".join(f"  {x}" for x in said)

    def as_dict(self) -> dict[str, Any]:
        return {
            "not_proven": self.nothing, "waits_for_main": self.waits, "proven_by_main": self.proven,
        }  # fmt: skip


def _whole_run(gates: dict[str, Any]) -> tuple[str, str]:
    """(when, commit) of the whole run of main that proved the item, ("", "") for none on record."""
    for gate in TEST_GATES:
        rec = gates.get(gate)
        if rec is None or rec.outcome != GateOutcome.PASSED.value:
            continue
        ev = rec.evidence or {}
        scope = LB.value(ev, "ci_scope") or {}
        ran = (
            scope.get("sha")
            if scope.get("scope") == "deferred-run"
            else ev.get("covering_tree_sha")
        )
        if ran:
            return rec.at, str(ran)[:SHA_SHOWN]
    return "", ""


def checks_of(it: Item | None) -> Checks:
    """The checks of ``it`` that prove nothing, those main's whole run still has to answer, and whether
    one has: then a partial test gate from before it is answered as well."""
    gates = it.gates if it is not None else {}
    at, commit = _whole_run(gates)
    nothing, waits = {}, []
    for name, rec in sorted(gates.items()):
        if rec.outcome not in _UNPROVEN:
            continue
        tests = name in TEST_GATES and rec.outcome == GateOutcome.PARTIAL.value
        if tests and at and at >= rec.at:
            continue
        if DO.awaits_deferred_run(it, name):
            waits.append(name)
        else:
            nothing[name] = rec.outcome
    # a run from before a test gate that still proves nothing did not prove the item
    return Checks(nothing, waits, "" if set(TEST_GATES) & {*nothing, *waits} else commit)


def _how(it: Item | None) -> str:
    """How the completion of ``it`` stands today."""
    if it is None or it.state == DONE:
        return "completed"
    return "completed, then abandoned" if it.terminal else "completed, open again"


def shipped(events: Sequence[Event], state: State, cfg: Config, period: Period) -> Part:
    """What was completed or landed. Completed means recorded so: the checks that prove nothing are named."""
    done, merged = {}, set()
    for e in events:
        if period.holds(e.ts):
            if e.kind == "item.completed":
                done.setdefault(e.subject, e.ts)
            elif e.kind in _MERGES:
                merged.add(e.subject)
    rows, said = [], {}
    for iid in [*done, *sorted(merged - set(done))]:
        it = state.items.get(iid)
        if it is not None and it.kind not in WORK_KINDS and it.kind != "phase":
            continue
        how = _how(it) if iid in done else "merged, not completed"
        title = clip(it.title, cfg) if it else ""
        checks = checks_of(it)
        rows.append({"id": iid, "title": title, "how": how, **checks.as_dict()})
        said[iid] = f"{iid} ({how}): {short(title) or '?'}{checks.text()}"
    rows.sort(key=lambda r: (not r["not_proven"], not r["waits_for_main"]))  # what to look at first
    data = {
        "items": rows,
        "not_proven_otherwise": sum(bool(r["not_proven"]) for r in rows),
        "waiting_for_main": sum(bool(r["waits_for_main"]) for r in rows),
    }
    return Part([said[r["id"]] for r in rows], data)


def _given_by(row: dict[str, Any], period: Period) -> str:
    """What approved or denied a gated act, in words; "" for the operator's own answer."""
    if not row["policy"]:
        proven = E.judge(row, row["digest"]).ok
        return "" if proven else "an answer in your name without proof"
    rule = row["answered_by"].removeprefix("policy:")
    if rule == PO.RETRY_RULE_ID:
        return "the retry rule, after requests nobody answered"
    if rule not in PO.RULES:
        return f"ddflow itself, {rule}"
    if period.window is not None and rule in period.window.plan["rules"]:
        return f"the away window, rule {rule}"
    return f"a standing rule, {rule}"


def _item_of(ask: dict[str, Any]) -> str:
    """The item of a gated command's ask, `cmd:<verb>:<item>:<target>`; "" for another subject."""
    return next(iter(ask["subject"].split(":")[2:]), "")


def _undo(verb: str, item: str) -> str:
    return UNDO[verb].replace("ID", item or "ID") if verb in UNDO else ""


def _approvals(state: State, cfg: Config, period: Period) -> tuple[list[dict[str, Any]], int, int]:
    """The gated acts the period's answers allowed or denied without the operator, how many they answered
    themselves, and how many plain questions were answered: those approve nothing, and proving each
    against the chat would take longer than the rest of the report."""
    rows, own, questions = [], 0, 0
    for r in sorted(asks_of(state).values(), key=lambda r: (r["answered_at"], r["id"])):
        if r["state"] != ANSWERED or not period.holds(r["answered_at"]):
            continue
        if not r["verb"]:
            questions += 1
            continue
        if not (by := _given_by(r, period)):
            own += 1
            continue
        item = _item_of(r)
        rows.append(
            {
                "id": r["id"], "verb": r["verb"], "item": item, "by": by, "outcome": r["outcome"],
                "used": r["used"], "lasting": r["outcome"] == APPROVED and lasting(r["verb"]),
                "undo": _undo(r["verb"], item), "reason": clip(r.get("agent_reason", ""), cfg),
            }
        )  # fmt: skip
    return sorted(rows, key=lambda r: not r["lasting"]), own, questions


def _row_line(r: dict[str, Any]) -> str:
    said = "" if r["outcome"] == APPROVED else f" {r['outcome']}"
    why = f': "{short(r["reason"])}"' if r["reason"] else ""
    tail = f"  by {r['by']}" if r["lasting"] else f"  undo: {r['undo']}"
    return f"  {r['id']} {r['verb']} {r['item']}{said}{why}{tail}"


def _over_a_check(events: Sequence[Event], cfg: Config, period: Period) -> tuple[list, list]:
    """The items completed over an unmet condition and the gates skipped in the period."""
    forced, skipped = [], []
    for e in events:
        if not period.holds(e.ts):
            continue
        if e.kind == "item.completed" and (e.data.get("forced") or e.data.get("overridden")):
            over = "; ".join(clip(str(x), cfg) for x in e.data.get("overridden") or [])
            by = str(e.data.get("override_by") or e.agent)
            forced.append({"item": e.subject, "over": over or "not recorded", "by": by})
        elif e.kind == "gate.skipped":
            why = clip(str(e.data.get("reason", "")), cfg)
            gate = str(e.data.get("gate", ""))
            skipped.append({"item": e.subject, "gate": gate, "by": e.agent, "reason": why})
    return forced, skipped


def decided(
    events: Sequence[Event], state: State, cfg: Config, period: Period, *, rows: int
) -> Part:
    """What was approved, completed over a check or skipped without the operator, what lasts first."""
    given, own, questions = _approvals(state, cfg, period)
    forced, skipped = _over_a_check(events, cfg, period)
    lines: list[str] = []

    def listed(head: str, found: list[str]) -> None:
        if found:
            lines.extend([f"{head} ({len(found)})", *found[:rows]])
            if len(found) > rows:
                lines.append(f"  +{len(found) - rows} more (--json has them)")

    listed("CANNOT BE UNDONE", [_row_line(r) for r in given if r["lasting"]])
    by = Counter(r["by"] for r in given)
    for who, _n in by.most_common():
        listed(who, [_row_line(r) for r in given if r["by"] == who and not r["lasting"]])
    listed(
        "completed over an unmet condition",
        [f"  {f['item']}: {f['over']}  (by {f['by']})" for f in forced],
    )
    listed(
        "gates skipped",
        [f'  {s["item"]} {s["gate"]}: "{short(s["reason"])}"  (by {s["by"]})' for s in skipped],
    )
    if own or questions:
        lines.append(
            f"not listed: {own} act(s) you approved or denied yourself, and {questions} question(s) "
            "answered in chat (`ddflow approvals log`)"
        )
    data = {"by": dict(by), "rows": given, "forced": forced, "skipped": skipped}
    data |= {"you": own, "questions": questions}
    return Part(lines, data)


def _worked(events: Sequence[Event], state: State, period: Period) -> list[str]:
    """The work items claimed or renewed in the period, in the order they first were."""
    kinds = ("lease.acquired", "lease.renewed")
    seen = dict.fromkeys(e.subject for e in events if e.kind in kinds and period.holds(e.ts))
    return [i for i in seen if (it := state.items.get(i)) is not None and it.kind in WORK_KINDS]


def _why(it: Item, finished: str, asks: Iterable[dict[str, Any]], now: float, grace: float) -> str:
    if finished:
        return f"finished after the window, {clock.fmt_minute(finished)} UTC"
    mine = [r["id"] for r in asks if _item_of(r) == it.id]
    if mine:
        return f"waits for an answer: {', '.join(sorted(mine))}"
    if it.paused:
        return f"paused: {it.paused.get('note', '')}"
    if it.lease and it.lease.live(now, grace):
        return f"still being worked on by {it.lease.holder}"
    if it.lease:
        return f"left: the lease of {it.lease.holder} ran out"
    return f"nobody holds it, state {it.state}"


def not_done(
    events: Sequence[Event], state: State, cfg: Config, period: Period, now: float
) -> Part:
    """What was worked on and not finished, why, and what proves nothing; and the requests filed in the
    period that nobody answered."""
    ended = {e.subject: e.ts for e in events if e.kind == "item.completed"}  # the last one counts
    again = {e.subject: e.ts for e in events if e.kind == "item.reopened"}
    waiting = [r for r in asks_of(state).values() if status(r, now) == PENDING]
    rows, lines = [], []
    for iid in _worked(events, state, period):
        it = state.items[iid]
        finished = ended.get(iid, "")
        if finished and period.holds(again.get(iid, "")) and again[iid] > finished:
            finished = ""  # reopened in the period: what was finished did not hold
        if finished and clock.epoch(finished, default=0.0) < period.end:
            continue  # done in time, also when it was reopened later
        if it.terminal and not finished:
            continue  # abandoned: decided, not left
        checks = checks_of(it)
        why = clip(_why(it, finished, waiting, now, cfg.lease.grace_s), cfg)
        rows.append({"id": iid, "title": clip(it.title, cfg), "why": why, **checks.as_dict()})
        lines.append(f"{iid}: {why}{checks.text()}")
    asked = [r for r in waiting if period.holds(r["requested_at"])]
    for r in sorted(asked, key=lambda r: r["requested_at"]):
        lines.append(f"{r['id']} was never answered: {short(clip(r['text'], cfg))}")
    data = {
        "items": rows,
        "checks_not_proven": sum(len(r["not_proven"]) for r in rows),
        "unanswered": [r["id"] for r in asked],
    }
    return Part(lines, data)
