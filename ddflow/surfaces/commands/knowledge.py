"""`lesson`, `recall`, `research`, `bug`, `session`, `history` — the human surface for
`api.knowledge`.

`recall`'s renderer is the substantial one: it prints under a character BUDGET, because
the output goes into an agent's context and an unbounded dump of everything the project
remembers is not a recall, it is a denial of service against the thing you were about to
think about.
"""

from __future__ import annotations

import sys

from ...api import knowledge as A
from ...api.surf_knowledge import summarise_row
from ...core import clock
from ...core import provenance as PV
from ...core.events import OLDER_MARK, stamp_text
from ...core.redact import private_note
from .. import dedupe_flags as D
from ..context import FAIL, NOTHING, OK, Ctx
from ..declared.mutation_params import mutation_of
from ..declared.records import BUG_FIXED_FIELDS, BUG_INVALID_FIELDS, file_tasks_call

#: `event.kind` -> a verb a person reads. Imported from the CLI's table so there is one.
from ..history_verbs import HISTORY_VERBS
from ..render import emit_json, id_cell
from .bug_found import _bug_found


def _recorded_line(out, a) -> str:
    """`lesson X recorded`, with the inventory a pattern scanned and a NOTE per warning."""
    scanned = out.data.get("scanned", bool(a.pattern))  # a pattern stripped to nothing is no scan
    note = f" — inventory: {out.data.get('sites', 0)} site(s) now" if scanned else ""
    note += _private(out.data)
    return f"lesson {out.data['id']} recorded{note}" + "".join(
        f"\n  NOTE: {w}" for w in out.data.get("warnings", [])
    )


def cmd_lesson(a, c: Ctx) -> int:
    if a.lesson_cmd == "add":
        out = D.run(
            a,
            c,
            lambda answer: A.lesson_add(
                c.repo,
                A.LessonDraft(
                    title=a.title,
                    rule=a.rule or "",
                    why=a.why or "",
                    how=a.how or "",
                    summary=a.summary or "",
                    tags=a.tags or "",
                    seen_in=a.seen_in or "",
                    supersedes=a.supersedes or "",
                    pattern=a.pattern or "",
                    globs=a.globs or "",
                    id=a.id or "",
                    answer=answer,
                ),
                agent=c.requested_agent,
            ),
        )
        settled = D.settle(a, c, out)
        if settled is not None:
            return settled
        if out.exit:
            c.out(out.reason, out.body())
            return out.exit
        c.out(_recorded_line(out, a), out.body(("id", "sites", "inventory", "private_spans")))
        return OK
    if a.lesson_cmd == "verify":
        out = A.lessons_verify(c.repo, agent=c.requested_agent)
        c.out(out.data.get("text", "") or out.reason, out.body())
        return out.exit
    return FAIL


def _job_end(a, c: Ctx, AJ) -> int:
    """`job end`: one job, or every finished one (`--item` / `--all-finished`)."""
    out = AJ.job_end(
        c.repo,
        a.job or "",
        exit_code=a.exit_code,
        note=a.note or "",
        force=a.force,
        item=a.item or "",
        all_finished=a.all_finished,
        agent=c.requested_agent,
    )
    if "ended" in out.data:
        c.out(
            out.reason if out.exit else f"ended {len(out.data['ended'])} finished job(s)",
            out.body(("ended",)),
        )
        return out.exit
    code = out.data.get("exit_code")
    shown = "unknown" if code is None else code
    c.out(
        out.reason if out.exit else f"job {a.job} ended (exit {shown})",
        out.body(("id", "exit_code")),
    )
    return out.exit


def cmd_job(a, c: Ctx) -> int:
    from ...api import jobs as AJ

    if a.job_cmd == "run":
        out = AJ.job_run(
            c.repo,
            a.item,
            a.command,
            log_file=a.log or "",
            cwd=a.cwd or "",
            again=a.again,
            agent=c.requested_agent,
        )
        msg = (
            out.reason
            or out.data.get("already")
            or (f"job {out.data['id']} running as pid {out.data['pid']}; log {out.data['log']}")
        )
        c.out(
            msg,
            out.body(("id", "pid", "log", "cwd", *(["already"] if "already" in out.data else []))),
        )
        return out.exit
    if a.job_cmd == "add":
        out = AJ.job_add(
            c.repo,
            a.item,
            a.pid,
            command=a.command or "",
            log_file=a.log or "",
            agent=c.requested_agent,
        )
        c.out(
            out.reason if out.exit else f"job {out.data['id']} registered",
            out.body(("id", "pid", "log", "cwd")),
        )
        return out.exit
    if a.job_cmd == "end":
        return _job_end(a, c, AJ)
    out = AJ.job_list(c.repo, item=a.item or "", include_ended=a.all, agent=c.requested_agent)
    if c.json:
        emit_json(out.body("jobs"))
        return out.exit
    if out.exit == NOTHING:
        print(out.reason)
        return NOTHING
    for j in out.data["jobs"]:
        print(
            f"{j['id']}  {j['item']}  {j['status'].upper():9}  {j['detail']}\n    {j['command']}  -> {j['log']}"
        )
    return OK


def cmd_memory(a, c: Ctx) -> int:
    if a.memory_cmd == "add":
        out = D.run(
            a,
            c,
            lambda answer: A.memory_add(
                c.repo,
                a.text,
                tags=a.tags or "",
                id=a.id or "",
                answer=answer,
                agent=c.requested_agent,
            ),
        )
        settled = D.settle(a, c, out)
        if settled is not None:
            return settled
        msg = out.reason if out.exit else f"remembered {out.data['id']}{_private(out.data)}"
        c.out(msg, out.body(("id", "replaced", "private_spans")))
        return out.exit
    if a.memory_cmd == "forget":
        out = A.memory_forget(c.repo, a.id, reason=a.reason, agent=c.requested_agent)
        c.out(out.reason if out.exit else f"forgot {a.id}", out.body(("id",)))
        return out.exit
    out = A.memory_list(
        c.repo,
        query=a.query or "",
        limit=a.limit or 0,
        include_forgotten=a.all,
        agent=c.requested_agent,
    )
    if c.json:
        emit_json(out.body(("memories", "total_live")))
        return out.exit
    if out.exit == NOTHING:
        print(out.reason)
        return NOTHING
    for m in out.data["memories"]:
        gone = f"  [FORGOTTEN: {m['forgotten']}]" if m["forgotten"] else ""
        print(f"{m['id']}  {clock.fmt_date(m['at'])}  {m['text']}{gone}")
    return OK


def cmd_recall(a, c: Ctx) -> int:
    """One query across everything the project remembers, printed under a budget."""
    out = A.recall(
        c.repo,
        a.query,
        sources=a.sources or "",
        limit=a.limit,
        max_chars=a.max_chars,
        item=a.item or "",
        agent=c.requested_agent,
    )
    if a.item and not c.json:
        print(out.data["results"]["text"].rstrip() if not out.exit else out.reason)
        return out.exit
    if c.json:
        body = out.body("results")
        # A cut or folded answer says so in the body too: a reader of the JSON must not
        # take the packed hits for all of them. Strings, not lists: they are no source.
        pack = out.data.get("pack", {})
        for key, note in (("truncated", "cut_note"), ("folded", "fold_note")):
            if pack.get(note):
                body = {**body, key: pack[note]}
        emit_json(body)
        return out.exit
    if out.exit == NOTHING:
        print(out.reason)
        return NOTHING

    # The API already cut the answer to its budget (`services/contextpack.py`); this only
    # prints what it kept, in source order.
    results = out.data["_render"]["results"]
    pack = out.data["pack"]
    # BEFORE the records, so a recall cut short by the budget still carried it.
    print(PV.DATA_RULE)
    for table, label, why in out.data["_render"]["sources"]:
        rows = results.get(table)
        if not rows:
            continue
        print(f"\n## {label}  — {why}\n", end="")
        for r in rows:
            head, body = summarise_row(table, r)
            print(_recall_block(table, r, head, body), end="")
    if pack["fold_note"]:
        print(f"      … {pack['fold_note']}")
    if pack["truncated"]:
        print(f"      … truncated at {out.data['max_chars']} chars (--max-chars to raise)")
        return OK
    print(
        "\nRecall is a prompt to CHECK, not a verdict. A decision above is binding "
        "unless the operator says otherwise; a lesson is advice; a past prompt is "
        "context."
    )
    return OK


def _recall_block(table: str, r: dict, head: str, body: str) -> str:
    """One hit. A decision, lesson, memory or recorded prompt/note is somebody's words:
    it carries who recorded it and is fenced as data (`core/provenance.py`). A hit the
    index holds but the state cannot name is `unknown`, not unlabelled."""
    origin = PV.hit_origin(table, r)
    if origin is None:
        return f"  [{r.get('id', '?')}] {head}\n" + (f"      {body}\n" if body else "")
    kind = PV.hit_kind(table, r)
    text = head + (f"\n{body}" if body else "")
    fenced = PV.fence(kind, r.get("id", ""), text, origin, inline=False)
    return f"  [{r.get('id', '?')}] ({origin.label()})\n      {fenced}\n"


def cmd_research(a, c: Ctx) -> int:
    out = D.run(
        a,
        c,
        lambda answer: A.research_add(
            c.repo,
            A.Finding(
                question=a.question,
                verdict=a.verdict,
                claim=a.claim or "",
                mechanism=a.mechanism or "",
                falsifier=a.falsifier or "",
                probe=a.probe or "",
                probe_output=a.probe_output or "",
                sources=a.sources or "",
                budget=a.budget or "",
                item=a.item or "",
                id=a.id or "",
                answer=answer,
            ),
            agent=c.requested_agent,
        ),
    )
    # A failure, or a refused re-add of a taken id (exit 3), is reported by `finish`.
    done = D.finish(a, c, out)
    if done is not None:
        return done
    c.out(
        f"research {out.data['id']} recorded ({out.data['verdict']})",
        out.body(("id", "verdict")),
    )
    return OK


def _bug_file_tasks(a, c: Ctx) -> int:
    out = file_tasks_call(
        c.repo,
        {"id": a.id, "all": a.all, "dry_run": a.dry_run, "task": a.task},
        c.requested_agent,
    )
    if out.exit not in (OK, NOTHING):
        print(out.reason, file=sys.stderr)
        return out.exit
    if out.exit == NOTHING:
        c.out(out.reason, out.body(("filed", "linked", "tasks", "links", "dry_run", "preview")))
        return NOTHING
    would = "would file" if out.data["dry_run"] else "filed"
    lines = [f"{would} {len(out.data['filed'])} fix task(s), linked {len(out.data['linked'])}"]
    if out.data["preview"]:
        lines.insert(0, "dry run: nothing was written")
    lines += [f"  {b} -> {t}" for b, t in out.data["tasks"].items()]
    links = out.data["links"]
    lines += [f"  {b} -> {links[b]['task']} ({links[b]['state']})" for b in out.data["linked"]]
    c.out("\n".join(lines), out.body(("filed", "linked", "tasks", "links", "dry_run", "preview")))
    return OK


def _bug_invalid(a, c: Ctx) -> int:
    out = A.bug_invalid(
        c.repo,
        a.id,
        reason=a.reason or "",
        evidence=a.evidence or "",
        agent=c.requested_agent,
    )
    if out.exit != OK:
        print(out.reason, file=sys.stderr)
        return out.exit
    probe = f" (evidence: {a.evidence})" if a.evidence else ""
    c.out(
        f"bug {a.id} closed as invalid: {out.data['invalid_reason']}{probe}"
        + _fix_task_tail(out.data),
        out.body(BUG_INVALID_FIELDS),
    )
    return OK


def _bug_fixed(a, c: Ctx) -> int:
    out = A.bug_fixed(
        c.repo,
        a.id,
        regression_test=a.regression_test or [],
        lesson=a.lesson or "",
        lesson_title=getattr(a, "lesson_title", "") or "",
        lesson_rule=getattr(a, "lesson_rule", "") or "",
        changelog=getattr(a, "changelog", "") or "",
        verify_regression=not getattr(a, "skip_regression_verify", False),
        verify_reason=getattr(a, "verify_reason", "") or "",
        mutation=mutation_of(vars(a)),
        landed=getattr(a, "landed", "") or "",
        fix_commit=getattr(a, "fix_commit", "") or "",
        lint_exempt=getattr(a, "lint_exempt", "") or "",
        agent=c.requested_agent,
    )
    # Every non-OK exit, not just 1: checking only FAIL let a REFUSED unknown id print
    # "bug NOPE closed" and exit 0 while nothing was appended (B-cli-bugfixed-refusal-ok).
    if out.exit != OK:
        print(out.reason, file=sys.stderr)
        return out.exit
    verified = out.data.get("regression_verified", "")
    tail = f" [{verified}]" if verified else ""
    if verified == "could-not-run":
        tail += "\n  could not check: " + A.could_not_run_text(
            out.data.get("regression_verify") or {}
        )
    if out.data.get("landed"):
        tail += f"\n  fix landed in {out.data['landed'][:12]}" + _fix_task_tail(out.data)
    dups = out.data.get("open_duplicates") or []
    if dups:
        tail += (
            f"\n  open duplicates linked to {a.id}: {', '.join(dups)} -- close each explicitly "
            f"(`ddflow bug duplicate <id> --of {a.id}`, its own `bug fixed`, or `bug invalid`)"
        )
    c.out(
        f"bug {a.id} closed (regression: {out.data['regression_test']}){tail}"
        + _lesson_tail(out.data.get("lesson_capture") or {}),
        out.body(BUG_FIXED_FIELDS),
    )
    return OK


def cmd_bug(a, c: Ctx) -> int:
    verbs = {"found": _bug_found, "file-tasks": _bug_file_tasks, "invalid": _bug_invalid}
    return verbs.get(a.bug_cmd, _bug_fixed)(a, c)


def _lesson_tail(cap: dict) -> str:
    """What became of `--lesson-title`, said only when one was given."""
    if not cap:
        return ""
    if cap.get("dedupe_unavailable"):
        lead = f"\n  lesson {cap.get('captured')} filed UNCHECKED: the duplicate check could not run ({cap['dedupe_unavailable']})"
    elif cap.get("extended"):
        lead = f"\n  lesson added to {cap['extended']}, which it copies (no new lesson)"
    elif cap.get("not_captured"):
        return f"\n  lesson NOT captured: {cap['not_captured']}"
    else:
        lead = f"\n  lesson {cap.get('captured')} captured"
    rel = cap.get("related")
    return lead + (f", linked to {rel}, which it reads like" if rel else "")


def _fix_task_tail(data: dict) -> str:
    """What `bug invalid` did about the bug's fix task, said only when true: removed, still
    queued and why, or nothing to remove and why (roborev jobs 1299, 1300). The words are
    the API's own (`STILL_QUEUED`, `NOTHING_TO_REMOVE`); an unknown reason is said as is,
    never dressed as either."""
    gone = data.get("fix_task_removed", "")
    task, why = data.get("fix_task", ""), data.get("fix_task_kept", "")
    moved = data.get("needs_moved") or {}
    now = f"; {', '.join(moved['of'])} waits for {moved['to']} instead" if moved else ""
    if gone:
        return f"\nfix task {gone} removed from the queue{now}"
    if data.get("fix_task_abandoned"):
        tree = data.get("fix_task_tree", "")
        return (
            f"\nfix task {data['fix_task_abandoned']} ended (abandoned) and released from "
            f"your lease{now}" + (f"; {tree}" if tree else "")
        )
    if not task or not why:
        return ""
    if why == "held" and data.get("fix_task_holder"):
        return (
            f"\nfix task {task} stays in the queue: held by {data['fix_task_holder']}, "
            f"not you; it was not touched"
        )
    if why in A.STILL_QUEUED:
        return f"\nfix task {task} stays in the queue: {A.STILL_QUEUED[why]}"
    if why in A.NOTHING_TO_REMOVE:
        return f"\nfix task {task} is {A.NOTHING_TO_REMOVE[why]}; nothing to remove"
    return f"\nfix task {task} was not removed by this closure ({why})"


def _misread_hint(a) -> str:
    """The positional is the SESSION id; prose there means the words went in the wrong slot."""
    if any(ch.isspace() for ch in a.session):
        return (
            f"\nthe first argument is the SESSION id, not the text -- got {a.session!r}. "
            f"Pass the words with --text: "
            f'ddflow session {a.session_cmd} <session-id> --text "..."'
        )
    return ""


def _session_text(a, c: Ctx) -> str | None:
    """The words for `session prompt`/`note`: `--text`, else piped stdin.

    stdin because the operator's prompt is frequently multi-line and frequently contains
    the characters a shell would eat. A terminal on stdin is a person, not a pipe, and
    reading it waits for them forever -- so that is refused before reading (None). So is a
    positional that names no session: it is the operator's words in the id slot, and the
    stdin read that would follow blocks on an agent's open pipe (B-session-prompt-positional-hangs).
    """
    if a.text is not None:
        return a.text
    if a.session and not A.session_known(c.repo, a.session, agent=c.requested_agent):
        print(
            f"{a.session!r} is not a session id, so it is not read as one: the positional "
            f"argument of `session {a.session_cmd}` is the SESSION id. Pass the words with "
            f'--text: ddflow session {a.session_cmd} --text "..." (omit the id for the '
            f"latest open session)",
            file=sys.stderr,
        )
        return None
    if sys.stdin is None or sys.stdin.isatty():
        print(
            f"refusing to read the {a.session_cmd} text from a terminal: pass it with --text "
            f"(or pipe it on stdin). The positional argument is the session id, not the text."
            + _misread_hint(a),
            file=sys.stderr,
        )
        return None
    return sys.stdin.read()


def _where(d: dict) -> str:
    """Which session took the words, said when the caller did not name one."""
    how = d.get("how", "explicit")
    if how == "off":
        return " -- NOT recorded: session.log_prompts is off"
    if how == "explicit":
        return ""
    label = {"implicit": "implicit, new", "harness": "harness"}.get(how, how)
    return f" in session {d['session']} ({label})"


def _private(d: dict) -> str:
    """'; N private span(s) stripped' when the words held `<private>` spans; else ''."""
    note = private_note(d.get("private_spans", 0))
    return f"; {note}" if note else ""


def _on_item(d: dict) -> str:
    """' on item ID' for a note attached to an item; '' when the caller named none."""
    item = d.get("item") or ""
    return f" on item {item}" if item else ""


def _ended(d: dict) -> str:
    """The session that ended, then what the end did with the event log and left uncommitted."""
    lines = [f"ended {d['session']}" if d["session"] else "no open session of yours to end"]
    if sha := d.get("events_committed"):
        lines.append(f"event log committed as {sha[:10]}")
    return "\n".join([*lines, *(d[k] for k in ("events_note", "dirty_files") if d.get(k))])


def cmd_session(a, c: Ctx) -> int:
    if a.session_cmd == "start":
        out = A.session_start(
            c.repo, model=a.model or "", tool=a.tool or "", agent=c.requested_agent
        )
        c.out(out.data["session"], out.body(("session",)))
        return OK
    if a.session_cmd in ("prompt", "note"):
        text = _session_text(a, c)
        if text is None:
            return FAIL
        if a.session_cmd == "prompt":
            out = A.session_prompt(
                c.repo,
                a.session,
                text,
                item=a.item or "",
                relayed_by=getattr(a, "relayed_by", "") or "",
                agent=c.requested_agent,
            )
        else:
            out = A.session_note(
                c.repo, a.session, text, item=a.item or "", agent=c.requested_agent
            )
        if out.exit != OK:
            print(out.reason + _misread_hint(a), file=sys.stderr)
            return out.exit
        where = _where(out.data)
        if where.startswith(" -- NOT"):
            c.out(f"not recorded:{where[len(' -- NOT recorded:') :]}", out.body(("session", "how")))
        elif a.session_cmd == "prompt":
            c.out(
                f"recorded ({out.data['redactions']} redaction(s)){where}{_private(out.data)}",
                out.body(("redactions", "session", "how", "private_spans")),
            )
        else:
            c.out(
                f"noted{_on_item(out.data)}{where}{_private(out.data)}",
                out.body(("session", "how", "item", "private_spans")),
            )
        return OK
    if a.session_cmd == "adopt-orphans":
        out = A.session_adopt_orphans(c.repo, agent=c.requested_agent)
        if out.exit != OK:
            print(out.reason, file=sys.stderr)
            return out.exit
        c.out(f"adopted {out.data['adopted']} orphan(s)", out.body(("adopted",)))
        return OK
    if a.session_cmd == "end":
        out = A.session_end(c.repo, a.session, summary=a.summary or "", agent=c.requested_agent)
        if out.exit != OK:
            print(out.reason, file=sys.stderr)
            return out.exit
        said = [k for k in ("events_committed", "events_note", "dirty_files") if k in out.data]
        c.out(_ended(out.data), out.body(("session", *said)))
        return OK
    return FAIL


def _upgrade_detail(d: dict) -> str:
    """The history line for an `upgrade.applied` event: an upgrade, or a run's progress record."""
    status = d.get("status", "done")
    if status == "started":
        return f"run {d.get('run', '?')} started: {len(d.get('items') or [])} item(s)"
    if status == "step":
        return f"run {d.get('run', '?')}: {d.get('step', '?')} {d.get('step_status', '?')}"
    if status == "failed":
        return f"run {d.get('run', '?')} ended, nothing settled"
    # `stamp_text`, so a partial apply's marker is not shown as the release reached
    # (B439c42848f). It lives in `core.events`, which a surface may import -- the
    # architecture contract forbids importing the service.
    return (
        f"{stamp_text(d.get('from') or '')} -> {stamp_text(d.get('to') or '')}: "
        f"{', '.join(d.get('categories') or [])}"
    )


def _history_line(ev) -> str:
    """One event, as a line someone can read."""
    verb = HISTORY_VERBS.get(ev.kind, ev.kind)
    d = ev.data or {}
    detail = (
        d.get("title")
        or d.get("text")
        or d.get("summary")
        or d.get("question")
        or d.get("reason")
        or d.get("note")
        or ""
    )
    if ev.kind == "gate.recorded":
        detail = f"{d.get('gate', '?')} = {d.get('outcome', '?')}"
    elif ev.kind == "lease.acquired":
        detail = f"by {d.get('holder', '?')}"
    elif ev.kind == "item.completed" and d.get("sha"):
        detail = f"as {d['sha'][:8]}"
    elif ev.kind == "ddflow.seen":
        detail = f"{d.get('version', '?')} ({d.get('install', '?')})"
    elif ev.kind == "ddflow.capabilities":
        detail = f"{d.get('capability', '?')} (ddflow {d.get('version', '?')})"
    elif ev.kind == "upgrade.applied":
        detail = _upgrade_detail(d)
    elif ev.kind == "skew.overridden":
        detail = (
            f"{d.get('running', '?')} on a {d.get('log_version', '?')} log: {d.get('reason', '')}"
        )
    detail = " ".join(str(detail).split())[:88]
    if d.get(OLDER_MARK):  # after the cut: the mark is the part that must never be lost
        detail = f"{detail} [older ddflow {d[OLDER_MARK]}]"
    return f"  {clock.fmt_minute(ev.ts)}  {ev.agent:<14.14s} {id_cell(ev.subject)} {verb:<22s} {detail}"


#: a payload string longer than this is cut in `--json`, with a note saying so.
_JSON_FIELD_CAP = 500


def _cap(v, hit: list[bool]):
    """`v` with every string longer than the cap cut (recursing into dicts and lists)."""
    if isinstance(v, str) and len(v) > _JSON_FIELD_CAP:
        hit.append(True)
        return f"{v[:_JSON_FIELD_CAP]}... [truncated {len(v) - _JSON_FIELD_CAP} chars]"
    if isinstance(v, dict):
        return {k: _cap(x, hit) for k, x in v.items()}
    if isinstance(v, list):
        return [_cap(x, hit) for x in v]
    return v


def _bounded_events(events: list[dict]) -> list[dict]:
    """Copies of the events with any oversized string in `data` cut, however deeply nested,
    and `truncated: true` on the event so a reader knows the payload is not whole."""
    out = []
    for e in events:
        hit: list[bool] = []
        data = _cap(e.get("data") or {}, hit)
        out.append({**e, "data": data, **({"truncated": True} if hit else {})})
    return out


def cmd_history(a, c: Ctx) -> int:
    """One reverse-chronological timeline of everything that happened.

    `status`, `progress`, `replay` and `recall` each answer part of "what has happened
    here", and an operator asking that question had to know which to run. This is the
    plain answer: the log, newest first, filterable.
    """
    positional_item = getattr(a, "positional_item", "") or ""
    if a.item and positional_item and a.item != positional_item:
        print(
            f"history got two different item ids: positional {positional_item!r} "
            f"and --item {a.item!r}",
            file=sys.stderr,
        )
        return FAIL
    out = A.history(
        c.repo,
        item=a.item or positional_item,
        kind=a.kind or "",
        since=a.since or "",
        limit=a.limit,
        agent=c.requested_agent,
        by_agent=getattr(a, "by_agent", "") or "",
        tail=getattr(a, "tail", 0) or 0,
    )
    if c.json:
        body = out.body(("total", "shown", "events"))
        body["events"] = _bounded_events(body.get("events") or [])
        emit_json(body)
        return out.exit
    if out.exit == NOTHING:
        print(out.reason)
        return NOTHING
    shown, total = out.data["_render"]["events"], out.data["total"]
    if getattr(a, "tail", 0):
        print(f"{total} event(s); last {len(shown)}, oldest first:\n")
    else:
        print(f"{total} event(s); newest {len(shown)} first:\n")
    for e in shown:
        print(_history_line(e))
    if total > len(shown):
        print(f"\n  ... {total - len(shown)} older. --limit/--tail to see more.")
    print(
        "\n  Ordered by Lamport clock, not wall time: two agents have two clocks, and "
        "\n  sorting a merged history by timestamp interleaves them wrongly."
    )
    return OK
