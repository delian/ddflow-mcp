"""The quality debt an AUTOMATIC review skip leaves, moved into the queue
(D-skip-at-round-cap-default).

A standing rule (`policy:<id>`: `skip_exhausted_rounds_triaged`, `skip_after_unavailable`, the
retry threshold) that answers an agent's skip of a failed review gate sets the gate aside, not
its findings. Right after such a skip is recorded, this files:

- one bug per confirmed finding nobody fixed or filed (`review_debt.OPEN`), tagged
  `review-finding:<digest>` so a later skip never files it twice;
- one task per group of untriaged findings (the latest round's, per gate), tagged
  `review-untriaged:<key>` with the group's key;

each linked `related` to the gate's re-run follow-up (`gskip-...`) when one is open. A person's
own skip files nothing: the operator decided over those findings."""

from __future__ import annotations

import json
from pathlib import Path

from ...core.digest import content_digest
from ...infra.log import EventLog
from ...services.gates import review_debt as RD
from ...services.gates import skip_followup as SF
from ...services.items import TaskDraft, add_task
from ...services.logview import transaction_state
from .._base import _load
from .._dedupe import Answer
from ..knowledge.bugs import bug_found

FINDING_TAG = "review-finding"
UNTRIAGED_TAG = "review-untriaged"
_BUG_SEVERITIES = ("low", "medium", "high", "critical")
#: How many untriaged findings a task body lists by title (the rest are counted).
_LISTED = 20


def is_policy_skip(evidence: dict | None) -> bool:
    """Was this skip answered by a standing rule rather than a person?"""
    stamp = (evidence or {}).get("approval")
    return isinstance(stamp, dict) and stamp.get("via") == "policy"


def _tag(prefix: str, key: str) -> str:
    return f"{prefix}:{key[:16]}"


def _key(*parts: object) -> str:
    """A stable key of ``parts`` (the item, the gate and the finding digests): the same finding
    of the same item and gate is one record, wherever and however often it is filed."""
    return content_digest(json.dumps(list(parts), separators=(",", ":")))


def finding_bug_id(item: str, gate: str, digest: str) -> str:
    """The bug id of one confirmed finding: deterministic, so two automatic skips filing the
    same finding at once land on ONE bug (a re-report of a bug id merges, under the log lock)."""
    return f"Brf{_key(item, gate, digest)[:12]}"


def _bug_held(st, tag: str) -> str:
    """The LIVE bug already filed for this finding: a closed one (fixed or invalid) holds
    nothing while the finding itself is still confirmed and open."""
    for bid, bug in st.bugs.items():
        if tag in (bug.tags or []) and bug.open:
            return bid
    return ""


def _task_held(st, tag: str) -> str:
    """The LIVE task already filed for these findings: a finished one holds nothing, the
    findings it named are still untriaged."""
    for iid, it in st.items.items():
        if tag in (it.tags or []) and not it.removed and not it.terminal:
            return iid
    return ""


def _free_id(taken, base: str) -> str:
    """``base``, or ``base-2``, ``base-3``... past ids an earlier filing already used. Two
    skips racing from the same state still pick the same id, so they land on one record."""
    n, tid = 1, base
    while tid in taken:
        n += 1
        tid = f"{base}-{n}"
    return tid


def _link(log: EventLog, subject: str, target: str, agent: str) -> None:
    if target:
        log.append(
            "link.recorded",
            subject,
            {"relation": "related", "target": target, "by": agent,
             "reason": "filed by an automatic review skip"},
        )  # fmt: skip


def _file_bug(
    repo: Path, item: str, gate: str, f: RD.ReviewFinding, gskip: str, agent: str, bid: str = ""
) -> tuple[str, str]:
    """``(bug id, "")`` once filed, or ``("", why not)``; ``bid`` defaults to the finding's
    deterministic id (`finding_bug_id`)."""
    where = f" at {f.location}" if f.location else ""
    out = bug_found(
        repo,
        id=bid or finding_bug_id(item, gate, f.digest),
        title=f"{item} {gate}: {f.title}"[:200],
        summary=(
            f"Confirmed {gate} review finding on {item}{where}, neither fixed nor filed when "
            f"{gate} was skipped automatically by a standing approval rule: {f.title}. "
            f"Finding digest {f.digest}." + (f" Re-run follow-up: {gskip}." if gskip else "")
        ),
        severity=f.severity if f.severity in _BUG_SEVERITIES else "",
        item=item,
        tags=[FINDING_TAG, _tag(FINDING_TAG, _key(item, gate, f.digest))],
        answer=Answer(relation="new"),
        agent=agent,
        repro_capture="off",
    )
    if not out.ok:
        return "", f"{f.title!r}: {out.reason or 'bug found refused'}"
    return str(out.data.get("id", "")), ""


def _file_untriaged(
    log: EventLog, cfg, item: str, gate: str, rows: list[RD.ReviewFinding], gskip: str, key: str
) -> str:
    tag = _tag(UNTRIAGED_TAG, key)
    listed = "; ".join(
        f"{f.severity.upper() or '?'} {f.title}" + (f" ({f.location})" if f.location else "")
        for f in rows[:_LISTED]
    )
    more = f"; and {len(rows) - _LISTED} more" if len(rows) > _LISTED else ""
    with transaction_state(log) as st:
        if held := _task_held(st, tag):
            return held
        tid = _free_id(st.items, f"untriaged-{item}-{gate}-{key[:8]}")
        it = st.items.get(item)
        draft = TaskDraft(
            tid,
            parent=SF._parent_phase(st, it) if it is not None else "",
            title=f"Triage {len(rows)} untriaged {gate} finding(s) left by the skip of {item}",
            needs=[],
            globs=list(it.globs) if it is not None else [],
            body=(
                f"{gate} on {item} was skipped automatically by a standing approval rule with "
                f"{len(rows)} finding(s) of its latest round untriaged: {listed}{more}. Triage "
                f"each (`ddflow review triage {item} --gate {gate} --finding N`), fix or file "
                "every confirmed one." + (f" Re-run follow-up: {gskip}." if gskip else "")
            ),
            tags=[UNTRIAGED_TAG, tag, "no-deps"],
            priority=cfg.schedule.bug_priority,
            extra={"related": gskip} if gskip else {},
        )
        added = add_task(
            log, st, cfg, draft,
            dedupe="generated by an automatic review skip: keyed by its findings' digests",
        )  # fmt: skip
    return tid if added.ok else f"!{added.problem or 'task add refused'}"


class _Filing:
    """What one automatic skip filed, found already filed, or could not file."""

    def __init__(self) -> None:
        self.filed: list[str] = []
        self.held: list[str] = []
        self.failed: list[str] = []

    def note(self) -> str:
        parts = []
        if self.filed:
            parts.append(
                f"filed the findings this automatic skip left open: {', '.join(self.filed)}"
            )
        if self.held:
            parts.append(f"already filed: {', '.join(self.held)}")
        if self.failed:
            parts.append(
                "COULD NOT FILE (file them by hand, `ddflow bug found`): " + "; ".join(self.failed)
            )
        return "; ".join(parts)


def _file_open(repo, log, st, out: _Filing, item, gate, rows, gskip, agent) -> None:
    """One bug per confirmed finding nobody fixed or filed."""
    for f in (r for r in rows if r.state == RD.OPEN):
        if bid := _bug_held(st, _tag(FINDING_TAG, _key(item, gate, f.digest))):
            out.held.append(bid)
            continue
        # A closed bug under the finding's id would swallow the re-report (a re-report
        # never reopens a closed bug): the still-open finding gets a fresh, live bug.
        fresh = _free_id(st.bugs, finding_bug_id(item, gate, f.digest))
        bid, why = _file_bug(repo, item, gate, f, gskip, agent, fresh)
        if not bid:
            out.failed.append(why)
            continue
        _link(log, bid, gskip, agent)
        out.filed.append(bid)


def _file_group(log, cfg, st, out: _Filing, item, gate, rows, gskip) -> None:
    """One task for the group of untriaged findings."""
    untriaged = [r for r in rows if r.state == RD.UNTRIAGED]
    if not untriaged:
        return
    key = _key(item, gate, sorted(r.digest for r in untriaged))
    if tid := _task_held(st, _tag(UNTRIAGED_TAG, key)):
        out.held.append(tid)
        return
    tid = _file_untriaged(log, cfg, item, gate, untriaged, gskip, key)
    if tid.startswith("!"):
        out.failed.append(f"{len(untriaged)} untriaged finding(s): {tid[1:]}")
    else:
        out.filed.append(tid)


def file_after_policy_skip(repo: Path, cfg, item: str, gate: str, *, agent: str = "") -> str:
    """File the open findings of ``item``'s just-skipped ``gate``; returns the note for the
    skip's output ("" when there was nothing to file). A filing that fails is NAMED in the
    note, never dropped: the debt then has the operator's eye instead of no owner."""
    log, _cfg, st = _load(repo, agent)
    it = st.items.get(item)
    if it is None:
        return ""
    rows = RD.classify_findings(st, cfg, it, gate)
    if rows is None:
        out = _Filing()
        out.failed.append(f"{item}'s {gate} findings cannot be read back (`ddflow review show`)")
        return out.note()
    if not rows:
        return ""
    gskip = SF.open_followup(st, item, gate)
    out = _Filing()
    _file_open(repo, log, st, out, item, gate, rows, gskip, agent or log.agent_id)
    _file_group(log, cfg, st, out, item, gate, rows, gskip)
    return out.note()


def after_record(
    repo: Path, cfg, item: str, gate: str, outcome: str, evidence: dict | None, *, agent: str = ""
) -> str:
    """The filing note for a just-recorded ``outcome`` of ``gate``: only a standing rule's
    skip files anything (`is_policy_skip`); every other record returns ""."""
    if outcome != "skipped" or not is_policy_skip(evidence):
        return ""
    return file_after_policy_skip(repo, cfg, item, gate, agent=agent)
