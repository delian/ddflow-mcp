"""Fold handlers: bugs, lessons, decisions, research and memory.

`model.HANDLERS` maps each event kind to an `_h_*` function here -- directly, or through
the small wrapper or factory call it shows. Everything in this module is pure."""

from __future__ import annotations

import re
from typing import Any

from ..events import Event, changelog_of
from ..globs import mended
from ..records import Bug, Decision, Lesson, Memory, ResearchNote, State
from ..records.content import same_commit


def _definition(ev: Event) -> dict[str, Any]:
    d = ev.data
    return {
        "event": ev.id or ev.compute_id(),
        "agent": ev.agent,
        "lamport": ev.lamport,
        "ts": ev.ts,
        "title": str(d.get("title") or d.get("question") or ""),
        "data": dict(d),
    }


def _same(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """The same definition: the add-time `dedupe` check ran on each clone and may differ."""
    return {k: v for k, v in a.items() if k != "dedupe"} == {
        k: v for k, v in b.items() if k != "dedupe"
    }


def _authors(definition: dict[str, Any]) -> list[str]:
    return definition.get("authors") or [definition["agent"]]


def _contest(st: State, ev: Event, kind: str, current: Any) -> str:
    """Whether ``ev`` defines ``kind:id`` plainly (``""``), contests it (``"contested"``),
    or settles a contest (``"resolved"``).

    B230e852e10: a decision, lesson or research note recorded under one id by two agents
    used to fold last-writer-wins, and the decision handler mixed the two definitions
    field by field. The same rule as a rival `task.added` (B191) applies: a DIFFERENT
    definition from ANOTHER agent is a contest, kept whole beside the first and never
    merged; an identical one is not. The same agent re-recording its own is a revision
    and merges as it always did. A record carrying ``resolves`` (written by `ddflow
    resolve`) names the kept definition and replaces the contest. Older ddflow folds that
    event as an ordinary re-record, so it needs no new event kind.
    """
    key = f"{kind}:{ev.subject}"
    mine = _definition(ev)
    d = ev.data
    if d.get("resolves"):
        # The kept rival's own definition stands, not the resolver's envelope: a later
        # revision by its author must read as a revision, not as a rival of the resolver.
        kept = next(
            (r for r in (current.contested if current else []) if r["event"] == d.get("kept")), None
        )
        st.record_definitions[key] = kept or mine
        return "resolved"
    prior = st.record_definitions.get(key)
    if current is not None and current.contested:
        rivals = current.contested
        for i, r in enumerate(rivals):
            if r["agent"] == ev.agent:
                rivals[i] = mine  # a rival revising its own definition
                break
        else:
            if not any(_same(r["data"], d) for r in rivals):
                rivals.append(mine)
        if all(_same(r["data"], d) for r in rivals):
            # The rivals converged on one definition: nothing is disputed any more.
            current.contested = []
            st.record_definitions[key] = {**mine, "authors": sorted({r["agent"] for r in rivals})}
            return ""
        return "contested"
    if current is not None and prior is not None and ev.agent not in _authors(prior):
        if _same(prior["data"], d):
            # The same definition again: nothing is lost, but it now has two authors, so a
            # later revision by either is a revision, not a rival.
            prior["authors"] = sorted({*_authors(prior), ev.agent})
            return ""
        current.contested = [prior, mine]
        return "contested"
    st.record_definitions[key] = mine
    return ""


def _kept_at_by(prev: Any, ev: Event) -> tuple[str, str]:
    """(at, by) of the definition a settlement keeps: the kept one's own, so the rebuilt
    record reads as that agent wrote it, not as the agent that ran `resolve`."""
    kept = next((c for c in prev.contested if c["event"] == ev.data.get("kept")), None)
    return (kept["ts"], kept["agent"]) if kept else (prev.at or ev.ts, prev.by or ev.agent)


def _h_bug_found(st: State, ev: Event) -> None:
    """Merge, never replace. Folding `bug.found` after `bug.fixed` used to clear
    `fixed_at`, so a bug that was fixed (with its regression test) read as open."""
    bug = st.bugs.setdefault(ev.subject, Bug(id=ev.subject))
    bug.item = ev.data.get("item", "") or bug.item
    bug.summary = ev.data.get("summary", "") or bug.summary
    bug.found_evidence = ev.data.get("found_evidence", "") or bug.found_evidence
    bug.title = ev.data.get("title", "") or bug.title
    bug.severity = ev.data.get("severity", "") or bug.severity
    bug.scope = ev.data.get("scope", "") or bug.scope  # absent: the default, `project`
    bug.fix_task = ev.data.get("fix_task", "") or bug.fix_task
    bug.repro = dict(ev.data.get("repro") or {}) or bug.repro
    bug.globs = list(ev.data.get("globs") or bug.globs)
    bug.test_ids = [str(t) for t in ev.data.get("test_ids") or []] or bug.test_ids
    bug.test_base = str(ev.data.get("test_base") or "") or bug.test_base
    if not bug.found_at:  # only the first report sets tags: a re-report never undoes `bug tag`
        bug.tags = list(dict.fromkeys(ev.data.get("tags") or []))
    bug.found_at = bug.found_at or ev.ts
    bug.sightings += 1
    _merge_sighted(bug, ev)
    _merge_suite_failure(bug, ev.data)


def _merge_sighted(bug, ev) -> None:
    """Fold a `sighted` sighting into ``bug`` in place (DX-bug-repro-verify): `reproduced`
    yes|no with `runs` and `failures`. "yes" sticks -- the sighting that FAILED confirmed
    the bug, and a later non-failing run never unconfirms it -- while the counts are the
    last sighting that reached exit codes. Every sighting counts (`bug.sightings`),
    whatever its runs said: the first filed, a second one confirms the bug even when its
    run also passed, per "until a second sighting or a confirming run". Events folded
    before the field existed carry no `sighted` and change nothing."""
    sig = ev.data.get("sighted")
    if not isinstance(sig, dict):
        return
    if sig.get("reproduced") == "yes":
        bug.reproduced = "yes"
    elif sig.get("reproduced") == "no" and bug.reproduced != "yes":
        bug.reproduced = "no"
    runs = sig.get("runs")
    failures = sig.get("failures")
    if runs is None or failures is None:
        return  # a sighting missing a count is not a whole sighting (runs or failures);
        # folding runs alone would pair a run count with a stale failure count
    if not isinstance(runs, (int, str)) or not isinstance(failures, (int, str)):
        return  # a float count is not a whole count: fold nothing, never truncate 1.5 to 1
    try:
        new_runs = int(runs)
        new_failures = int(failures)
    except (TypeError, ValueError, OverflowError):
        return  # a persisted sighting whose counts cannot count folds nothing -- atomic:
        # a run count must not advance ahead of a failure count that could not count
    if new_runs < 0 or new_failures < 0:
        return  # a negative count folds nothing
    bug.repro_runs = new_runs
    bug.repro_failures = new_failures


#: The commit in the evidence of a deferred run's sighting (`services.ci.deferred_report`), for
#: one recorded before `suite_run` was a field.
_FAILED_ON = re.compile(r"^deferred whole-suite run \([^)]*\) on ([0-9a-f]{7,64});", re.M)


def _undo_stopped(bug: Bug) -> None:
    """Evidence folded after a stopped-failing closure contradicts it: the bug is open again. The
    closure took its fix task out of the queue, so it needs another."""
    if bug.stopped_at:
        bug.stopped_at = bug.passed_sha = bug.fix_task = ""


def _merge_suite_failure(bug: Bug, data: dict[str, Any]) -> None:
    """The whole-suite run that saw the bug's tests fail (`suite_run` {sha, run}). A failure
    after a pass means the bug alternates: `flaky` sticks, and the passes count from zero. One
    after the bug was closed as stopped failing (another clone's run) contradicts the closure."""
    run = data.get("suite_run")
    if run is None and (said := _FAILED_ON.search(str(data.get("found_evidence") or ""))):
        run = {"sha": said[1]}
    if not isinstance(run, dict) or not run.get("sha"):
        return
    if run.get("run") and run["run"] == bug.failed_run:
        return  # the same failing run again, not another failure
    bug.flaky = bug.flaky or bool(bug.passes)
    bug.passes = []
    _undo_stopped(bug)
    bug.failed_sha, bug.failed_run = str(run["sha"]), str(run.get("run") or "")


def _answers_last_failure(bug: Bug, data: dict[str, Any]) -> bool:
    """Whether the event's evidence is about what ``bug`` waits for now (`Bug.failure`)."""
    return all(str(data.get(k) or "") == v for k, v in bug.failure.items())


def _h_bug_run_passed(st: State, ev: Event) -> None:
    """One whole-suite run passed every test the bug names. A run delivered twice is one run;
    a pass on the commit that failed shows an intermittent test, not a repaired one. The event
    names the failure it answers (`Bug.failure`): one written by a clone that had not
    seen the bug's last failure says nothing about it, wherever a merge of the logs sorts it."""
    sha, run = str(ev.data.get("sha") or ""), str(ev.data.get("run") or "")
    bug = st.bugs.setdefault(ev.subject, Bug(id=ev.subject))
    if not sha or not run or any(p["run"] == run for p in bug.passes):
        return
    if not _answers_last_failure(bug, ev.data):
        return
    if same_commit(sha, bug.failed_sha):
        bug.flaky = True
        _undo_stopped(bug)
    bug.passes.append({"sha": sha, "run": run, "at": ev.ts})


def _h_bug_stopped_failing(st: State, ev: Event) -> None:
    """Closed as no longer failing, fix not identified. An event without both commits and the
    runs closes nothing: the claim is exactly that evidence. Nor does one for a bug that is flaky
    by now or has failed since (another clone's run), or whose two commits are one."""
    d = ev.data
    bug = st.bugs.setdefault(ev.subject, Bug(id=ev.subject))
    if bug.stopped_at or not (d.get("failed_sha") and d.get("passed_sha") and d.get("runs")):
        return
    failed, passed = str(d["failed_sha"]), str(d["passed_sha"])
    if bug.flaky or same_commit(failed, passed) or not _answers_last_failure(bug, d):
        return
    bug.stopped_at, bug.failed_sha, bug.passed_sha = ev.ts, failed, passed


def _h_bug_tagged(st: State, ev: Event) -> None:
    """`bug.tagged`: the bug's tag list after an add/remove, whether it is open or closed."""
    bug = st.bugs.setdefault(ev.subject, Bug(id=ev.subject))
    bug.tags = list(ev.data.get("tags") or [])


def _h_bug_reported_upstream(st: State, ev: Event) -> None:
    """A report about a ddflow-scoped bug went (or was prepared) upstream. Merge, never
    blank: a later event fills what an earlier one (say, a prepared report with no url
    yet) left empty, and an empty field never blanks one that is set."""
    bug = st.bugs.setdefault(ev.subject, Bug(id=ev.subject))
    d = ev.data
    bug.upstream_url = str(d.get("url", "") or "") or bug.upstream_url
    bug.upstream_number = str(d.get("number", "") or "") or bug.upstream_number
    bug.upstream_delivery = str(d.get("delivery", "") or "") or bug.upstream_delivery
    bug.upstream_digest = str(d.get("digest", "") or "") or bug.upstream_digest
    # Only a recorded `sent_at` says it went: a prepared report has none yet.
    bug.upstream_sent_at = str(d.get("sent_at", "") or "") or bug.upstream_sent_at


def _h_bug_fixed(st: State, ev: Event) -> None:
    bug = st.bugs.setdefault(ev.subject, Bug(id=ev.subject))
    bug.fixed_at = ev.ts
    bug.regression_test = ev.data.get("regression_test", "")
    bug.regression_tests = list(
        ev.data.get("regression_tests") or ([bug.regression_test] if bug.regression_test else [])
    )
    bug.lesson = ev.data.get("lesson", "")
    # A keyless event (an older writer, a re-close) leaves a recorded line alone.
    bug.changelog = changelog_of(ev.data.get("changelog")) or bug.changelog


def _h_bug_invalid(st: State, ev: Event) -> None:
    """The first closure as invalid is the one kept: `api.bug_invalid` refuses a second,
    so two can only meet from clones that each closed it, and the reason recorded first
    is the one the record already showed. Never touches `fixed_at` -- see `Bug.resolution`."""
    bug = st.bugs.setdefault(ev.subject, Bug(id=ev.subject))
    if bug.invalid_at:
        return
    bug.invalid_at = ev.ts
    bug.invalid_reason = ev.data.get("reason", "")
    bug.evidence = ev.data.get("evidence", "")


def _h_bug_reopened(st: State, ev: Event) -> None:
    """Undo a closure, whatever it claimed (B7bdcc6b212: a completion closed bugs it never
    fixed, and neither `bug found` nor `bug invalid` could say so). The closure's events
    stay in the log; the record reads open again, and ``fix_task`` is what the writer
    decided (`api.bug_reopen`), "" when the old one cannot fix it."""
    bug = st.bugs.setdefault(ev.subject, Bug(id=ev.subject))
    bug.fixed_at = bug.regression_test = bug.lesson = ""
    bug.regression_tests = []
    bug.changelog = {}
    bug.invalid_at = bug.invalid_reason = bug.evidence = ""
    bug.stopped_at = bug.passed_sha = ""
    bug.passes = []  # the closure was wrong: what it rested on proves nothing now
    bug.fix_task = str(ev.data.get("fix_task", bug.fix_task) or "")
    bug.reopened_at = ev.ts
    bug.reopen_reason = ev.data.get("reason", "")


def _h_lesson(st: State, ev: Event) -> None:
    """Merge, never replace — the same rule `_h_decision` and `_h_bug_found` follow.

    Shard merges reorder, so a re-record of a lesson can fold AFTER the supersession
    that retired it. Rebuilding the object wholesale dropped `superseded_by`, and the
    retired lesson walked back into the reconstruction brief's standing knowledge and
    into `recall` — advice the project had explicitly replaced, presented as current.
    """
    d = ev.data
    prev = st.lessons.get(ev.subject)
    mode = _contest(st, ev, "lesson", prev)
    if mode == "contested":
        return
    if mode == "resolved" and prev is not None:
        at, by = _kept_at_by(prev, ev)
        prev = Lesson(id=ev.subject, superseded_by=prev.superseded_by, at=at, by=by)
    st.lessons[ev.subject] = Lesson(
        id=ev.subject,
        title=d.get("title", "") or (prev.title if prev else ""),
        rule=d.get("rule", "") or (prev.rule if prev else ""),
        why=d.get("why", "") or (prev.why if prev else ""),
        how=d.get("how", "") or (prev.how if prev else ""),
        summary=d.get("summary", "") or (prev.summary if prev else ""),
        seen_in=list(d.get("seen_in", [])),
        tags=list(d.get("tags", prev.tags if prev else [])),
        # Merged like every other field, not replaced: a re-record that omits the pattern
        # must not silently disarm the ratchet. Re-scanning and finding nothing is how an
        # inventory shrinks; forgetting the pattern is how it disappears.
        pattern=d.get("pattern", "") or (prev.pattern if prev else ""),
        globs=mended(list(d.get("globs", prev.globs if prev else []))),
        sites=list(d.get("sites", prev.sites if prev else [])),
        at=prev.at if prev and prev.at else ev.ts,
        superseded_by=prev.superseded_by if prev else "",
        by=prev.by if prev and prev.by else ev.agent,
    )
    for sid in d.get("supersedes", []):
        if sid in st.lessons:
            st.lessons[sid].superseded_by = ev.subject
    if prev and prev.seen_in:
        st.lessons[ev.subject].seen_in = list(
            dict.fromkeys(prev.seen_in + st.lessons[ev.subject].seen_in)
        )


def _keep_earlier(held: Decision | None, dec: Decision, ev: Event) -> None:
    """Who decided belongs to what it was said of: what goes beyond ``held`` is whose ``ev`` says,
    and other words keep the old ones in ``earlier`` with whose they were
    (B-decision-rewrite-keeps-operators-word)."""
    if held is None:
        return
    dec.earlier = held.earlier
    if not (held.title or held.decision):
        return  # no words yet: only an id that another decision named
    if dec.goes_beyond(held):
        dec.decided_by = ev.data.get("decided_by", "")
    if held.words() != dec.words():
        whose = {"decided_by": held.decided_by, "until": ev.ts, "reworded_by": ev.agent}
        dec.earlier = [*held.earlier, held.words() | whose]


def _h_decision(st: State, ev: Event) -> None:
    """Record an architectural decision.

    Merges rather than replaces, for the same reason every other handler here does: a
    shard merge can deliver a supersession before the decision it supersedes, and
    replacing would drop the marker that is already correct.
    Who decided is not merged into other words: see `_keep_earlier`.
    """
    d = ev.data
    if ask := d.get("attested_by"):  # also of a record that a contest keeps out
        st.vouched.setdefault(str(ask), Decision.said(ev.subject, d))
    prev = st.decisions.get(ev.subject)
    mode = _contest(st, ev, "decision", prev)
    if mode == "contested":
        return
    held = prev
    if mode == "resolved" and prev is not None:
        at, by = _kept_at_by(prev, ev)
        prev = Decision(id=ev.subject, superseded_by=prev.superseded_by, at=at, by=by)
    dec = Decision(
        id=ev.subject,
        title=d.get("title", "") or (prev.title if prev else ""),
        context=d.get("context", "") or (prev.context if prev else ""),
        decision=d.get("decision", "") or (prev.decision if prev else ""),
        consequences=d.get("consequences", "") or (prev.consequences if prev else ""),
        alternatives=d.get("alternatives", "") or (prev.alternatives if prev else ""),
        globs=mended(list(d.get("globs", prev.globs if prev else []))),
        tags=list(d.get("tags", prev.tags if prev else [])),
        sources=list(d.get("sources", prev.sources if prev else [])),
        status=d.get("status", "accepted"),
        decided_by=d.get("decided_by", "") or (prev.decided_by if prev else ""),
        supersedes=list(d.get("supersedes", prev.supersedes if prev else [])),
        superseded_by=prev.superseded_by if prev else "",
        at=prev.at if prev and prev.at else ev.ts,
        item=d.get("item", "") or (prev.item if prev else ""),
        by=prev.by if prev and prev.by else ev.agent,
        saw=list(d["saw"]) if d.get("saw") is not None else (prev.saw if prev else None),
    )
    _keep_earlier(held, dec, ev)
    # `superseded_by` and `status` are one fact, so derive the second from the first
    # instead of storing it twice and hoping they agree. A shard merge can deliver
    # `decision.superseded` BEFORE a re-record of the decision it retired; the
    # re-record then carried the default `status="accepted"` and the reconstruction
    # presented a reversed decision as the one in force.
    if dec.superseded_by:
        dec.status = "superseded"
    st.decisions[ev.subject] = dec
    for old in dec.supersedes:
        target = st.decisions.setdefault(old, Decision(id=old))
        target.superseded_by = ev.subject
        target.status = "superseded"


def _h_decision_superseded(st: State, ev: Event) -> None:
    """Mark a decision replaced. Never deletes: the history of how the architecture
    got here is the part a rebuild most needs."""
    target = st.decisions.setdefault(ev.subject, Decision(id=ev.subject))
    target.superseded_by = ev.data.get("by", "")
    target.status = "superseded"


def _h_research(st: State, ev: Event) -> None:
    d = ev.data
    # Replace-on-record already (no merge), so only the contest needs deciding here.
    prev = st.research.get(ev.subject)
    mode = _contest(st, ev, "research", prev)
    if mode == "contested":
        return
    at = _kept_at_by(prev, ev)[0] if mode == "resolved" and prev is not None else ev.ts
    st.research[ev.subject] = ResearchNote(
        id=ev.subject,
        question=d.get("question", ""),
        claim=d.get("claim", ""),
        mechanism=d.get("mechanism", ""),
        falsifier=d.get("falsifier", ""),
        probe=d.get("probe", ""),
        probe_output=d.get("probe_output", ""),
        verdict=d.get("verdict", "THEORETICAL"),
        sources=list(d.get("sources", [])),
        tags=list(d.get("tags", [])),
        budget=d.get("budget", ""),
        at=at,
        item=d.get("item", ""),
    )


def _h_memory(st: State, ev: Event) -> None:
    """Merge, never replace -- a re-record that omits a field keeps the old one, and a
    re-record of a forgotten memory brings it back, which is what re-recording it means."""
    d = ev.data
    prev = st.memories.get(ev.subject)
    st.memories[ev.subject] = Memory(
        id=ev.subject,
        text=d.get("text", "") or (prev.text if prev else ""),
        tags=list(d.get("tags", prev.tags if prev else [])),
        at=prev.at if prev and prev.at else ev.ts,
        origin_at=d.get("origin_at", "") or (prev.origin_at if prev else ""),
        by=prev.by if prev and prev.by else ev.agent,
        source=d.get("source", "") or (prev.source if prev else ""),
        forgotten="",
    )


def _h_memory_forgotten(st: State, ev: Event) -> None:
    m = st.memories.get(ev.subject)
    if m is not None:
        m.forgotten = ev.data.get("reason", "") or "forgotten"


def _h_memory_redacted(st: State, ev: Event) -> None:
    """A superseded `memory.recorded` event's text was redacted from the log (the sanctioned
    redaction, D-event-log-redaction-forward): record WHICH event was redacted, so the audit
    trail the redaction promises survives a reconstruction. The re-record's new event follows
    in the same transaction and is the memory's live text; this set records the redaction."""
    eid = ev.data.get("event")
    if isinstance(eid, str) and eid:
        st.redacted_memory_events.add(eid)
