"""The completion report of one item, gathered from the log: `ddflow report ITEM`.

What an agent's last message used to retell in 400-700 words -- the shas, the regression tests
and whether `complete` verified them, each gate's outcome and who reviewed, the gates recorded by
hand, what ran on an earlier tree, the overrides, what was filed, what is still open and what was
not done -- is all already in the log. This module reads it back as one fixed dict; `report_render`
turns that into the text and the template (`agent_report.md`) lays it out. Nothing here writes.
"""

from __future__ import annotations

from typing import Any

from ..core.records import State
from ..infra import worktree as W
from . import ledger as LG
from . import report_closing as RC
from . import report_gates as RG
from .completion import changed_paths
from .gates.review_author import one_model_on_risk
from .pipeline_diff import effective_pipeline


def _title(*texts: str | None, cap: int) -> str:
    """The first non-empty of ``texts``, cut to ``cap``: one cutter for every record kind ([session].report_title_chars / report_summary_chars)."""
    return next((t for t in texts if t), "")[:cap]


def _bug_tests(events, st: State, item_id: str, cap: int) -> list[dict[str, Any]]:
    """The bugs this item fixed, with their regression tests and what `complete`/`bug fixed`
    made of them: ``verified`` (failed on the unfixed code), ``overridden`` (with the reason),
    ``could-not-run`` or ``not-applicable``."""
    it = st.items[item_id]
    mine = {b.id for b in st.bugs.values() if b.fix_task == item_id} | set(it.fixes)
    fixed = {}
    for ev in events:  # the last close of each bug wins
        if ev.kind == "bug.fixed" and ev.subject in mine:
            fixed[ev.subject] = ev.data
    rows = []
    for bid in sorted(mine):
        data = fixed.get(bid, {})
        bug = st.bugs.get(bid)
        verify = (
            data.get("regression_verify") if isinstance(data.get("regression_verify"), dict) else {}
        )
        rows.append(
            {
                "bug": bid,
                "summary": (_title(bug.title, bug.summary, cap=cap) if bug else ""),
                "tests": list(
                    data.get("regression_tests") or (bug.regression_tests if bug else [])
                ),
                "verified": data.get("regression_verified", "") or ("" if data else "not closed"),
                "reason": str(verify.get("reason") or "")[:240],
                "open": bool(bug and bug.open),
            }
        )
    return rows


def _window(events, item_id: str, who: str) -> tuple[str, str]:
    """(start, end) of the work: the first claim by ``who`` when they held the item, else the
    item's first claim, and the end of the run: the agent's next claim of another item after the
    completion, else the open end ("" before completion). Only the window is widened by
    the fallback: ``_filed`` still keeps just the records ``who`` wrote.
    """
    claims = [ev for ev in events if ev.kind == "lease.acquired" and ev.subject == item_id]
    # The claim of ``who``; the item's first claim when ``who`` never held it (an agent that
    # completed work another claimed).
    mine = [ev for ev in claims if not who or ev.data.get("holder") == who]
    start = (mine or claims)[0].ts if claims else ""
    end = max(
        (ev.ts for ev in events if ev.kind == "item.completed" and ev.subject == item_id),
        default="",
    )
    # The run goes on after `complete` (the lesson written last, the follow-up task): it ends
    # when ``who`` claims another item, not at the completion.
    if who and mine and end:
        later = [
            ev.ts
            for ev in events
            if ev.kind == "lease.acquired"
            and ev.subject != item_id
            and ev.data.get("holder") == who
            and ev.ts > end
        ]
        end = min(later, default="")
    return start, end


#: The records besides bugs and tasks an agent files: event kind -> (noun, State table, title).
_NOTE_KINDS = {
    "lesson.recorded": ("lesson", "lessons", lambda r: r.title),
    "research.recorded": ("research", "research", lambda r: r.claim or r.question),
    "decision.recorded": ("decision", "decisions", lambda r: r.title),
}


def _note(st: State, ev, item_id: str, cap: int) -> dict[str, Any] | None:
    noun, table, title = _NOTE_KINDS[ev.kind]
    rec = getattr(st, table).get(ev.subject)
    if rec is None:
        return None
    return {
        "id": rec.id,
        "kind": noun,
        "title": _title(title(rec), cap=cap),
        "linked": getattr(rec, "item", "") == item_id or item_id in getattr(rec, "seen_in", []),
    }


def _filed(events, st: State, item_id: str, who: str, cap: int) -> dict[str, list[dict[str, Any]]]:
    """Bugs, tasks, lessons, research and decisions recorded while the item was worked: linked to
    it, or by ``who`` from its claim to the end of the run (see `_window`). Each with whether it is still open."""
    run = run_of(events, item_id, who)

    def inside(ev) -> bool:
        return run(ev.ts, ev.agent)

    bugs, tasks = {}, {}
    notes: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev.kind == "bug.found" and ev.subject in st.bugs:
            if st.bugs[ev.subject].item == item_id or inside(ev):
                bugs[ev.subject] = st.bugs[ev.subject]
        elif (
            ev.kind == "task.added"
            and ev.subject != item_id
            and ev.subject in st.items
            and inside(ev)
        ):
            tasks[ev.subject] = st.items[ev.subject]
        elif ev.kind in _NOTE_KINDS:
            note = _note(st, ev, item_id, cap)
            if note and (note["linked"] or inside(ev)):
                notes[ev.subject] = note  # once per record: a merge records it again
    return {
        "notes": list(notes.values()),
        "bugs": [
            {
                "id": b.id,
                "title": _title(b.title, b.summary, cap=cap),
                "open": b.open,
                "fix_task": b.fix_task,
                "linked": b.item == item_id,
            }
            for b in bugs.values()
        ],
        "tasks": [
            {
                "id": t.id,
                "title": _title(t.title, cap=cap),
                "open": t.state not in ("done", "abandoned"),
                "linked": False,  # `task add` has no --item: the window is the only link
            }
            for t in tasks.values()
        ],
    }


def run_of(events, item_id: str, who: str):
    """Whether a time and an agent are of ``who``'s run on the item (see `_window`)."""
    start, end = _window(events, item_id, who)

    def inside(ts: str, agent: str) -> bool:
        return bool(start) and ts >= start and (not end or ts <= end) and (not who or agent == who)

    return inside


def _landing(repo, cfg, it, led: dict[str, Any], gates: list[dict[str, Any]]) -> dict[str, Any]:
    merge = next((g for g in gates if g["gate"] == "merge"), {})
    head = merge.get("branch_head", "")
    commits: list[str] = []
    if it.landed_before and head:
        r = W.git(repo, "log", "--format=%h", f"{it.landed_before}..{head}")
        commits = r.out.split() if r.ok else []
    return {
        "merge_sha": it.merged_sha or led.get("sha", ""),
        "branch": it.branch,
        "branch_head": head,
        "base": it.base,
        "commits": commits[: cfg.session.report_commits],
        "commits_total": len(commits),
        "completed_at": led.get("completed_at", "") if led else it.completed_at,
        "completed_by": led.get("completed_by", "") if led else "",
    }


def _holder(events, it) -> str:
    """Who holds the item, else who held it last: its lease ends with the merge."""
    if it.lease:
        return it.lease.holder
    held = (e for e in reversed(events) if e.kind == "lease.acquired" and e.subject == it.id)
    return next((str(e.data.get("holder") or "") for e in held), "")


def collect(
    repo, events, st: State, cfg, item_id: str, agent: str = "", *, local: bool = True
) -> dict[str, Any] | None:
    """The report of ``item_id``, or None when there is no such item. ``agent`` narrows what was
    filed to that agent's records (default: the agent that completed the item). ``local`` False
    leaves out the commands ddflow refused, which are kept off the event log on purpose
    (`services.refusals`): for a report that is written into it."""
    it = st.items.get(item_id)
    if it is None or it.removed:
        return None
    led = LG.build(events, item_id) or {}
    who = agent or led.get("completed_by", "") or _holder(events, it)
    pipeline = effective_pipeline(repo, cfg, it)
    rows = RG.rows(st, cfg, it, events, pipeline)
    landed = it.merged_sha or led.get("sha", "")
    stale = RG.earlier_tree(st, cfg, item_id, repo, landed)
    for r in rows:
        r["earlier_tree"] = stale.get(r["gate"], "")
    landing_d = _landing(repo, cfg, it, led, rows)
    RG.mark_missed_final(rows, str(landing_d.get("branch_head") or ""))
    sc = cfg.session
    filed = _filed(events, st, item_id, who, sc.report_title_chars)
    tests = _bug_tests(events, st, item_id, sc.report_summary_chars)
    inside = run_of(events, item_id, who)
    past = RC.history(events, item_id, sc.report_note_chars)
    for r in rows:
        r["history"] = past.get(r["gate"], [])
    refused, unknown = RC.refused(repo, events, _window(events, item_id, who)[0], inside)
    early = RC.refused_before(repo, events, st, item_id, who, inside)
    if not local:  # what goes into the log names their number, never the command lines
        unknown = "; ".join(filter(None, [RC.number(refused, early), unknown]))
        refused, early = ([r for r in rs if not r.kept_here] for rs in (refused, early))
    count = RC.commands([*early, *refused])
    filed["matched"] = RC.matched(events, st, inside, sc.report_title_chars)
    filed["refused"], filed["refusals_unknown"] = count, unknown
    overrides = RG.overrides(it, led, tests, rows)
    overrides += RC.approvals(st, item_id, inside)
    overrides += [f"{RC.BEFORE}: {said}" for said in RC.tell(early)] + RC.tell(refused)
    not_done = RG.not_done(it, led, rows, pipeline, tests) + RC.silent(rows)
    not_done += one_model_on_risk(it, changed_paths(repo, it), cfg.review.risk_globs)
    not_done += RC.helpers_out(events, item_id, inside) + RC.not_settled(refused)
    follow = [f"{b['id']} (bug, open)" for b in filed["bugs"] if b["open"]]
    follow += [f"{t['id']} (task, open)" for t in filed["tasks"] if t["open"]]
    return {
        "item": {"id": it.id, "title": it.title, "kind": it.kind, "state": it.state, "agent": who},
        "landing": landing_d,
        "regression": {"bugs": tests, "test_files": list(led.get("done", {}).get("tests", []))},
        "gates": rows,
        "overrides": overrides,
        "filed": filed,
        "follow_ups": follow,
        "not_done": not_done,
    }
