"""`status`, `show`, `recover`, `rebuild` — the human surface for `api.reporting`.

Each renders an `Outcome`. Where the prose needs objects rather than dicts — sorting
completed tasks by `completed_at`, calling `GateStatus.render()` — it reads them from the
Outcome's `_render` bucket, which is stripped from every wire body by `Outcome.body`. The
point is that the log is folded ONCE per command.
"""

from __future__ import annotations

import sys
import time

from ...api import reporting as A
from ...api import surf_reporting as R
from ...core import provenance as PV
from ...views import output_caps as OC
from ...views.markdown import (
    addenda_lines,
    cap_held,
    harness_line,
    may_hold_work,
    needs_salvage,
)
from ...views.progress import status_tasks_note
from ..context import FAIL, OK, REFUSED, Ctx
from ..declared.setup import doctor_history_kwargs
from ..render import emit_json
from ..startcost_texts import start_texts
from ..vocabulary import sources
from .lifecycle import _next_without_plan
from .setup import cmd_upgrade


def taken_over_note(it) -> str:
    """ " (previously taken over by X ...)" for a displayed claim another holder took over
    and released (D-contest-redisplay), "" otherwise."""
    by = it.lease_taken_over_by() if it.lease is not None else ""
    if not by:
        return ""
    return (
        f" (previously taken over, first by {by}; still in an unresolved contest -- "
        f"`ddflow resolve {it.id} --keep <event-id|agent>`)"
    )


def _stale_worktree_note(c, it, wt) -> str:
    """A note when the recorded worktree and branch are both gone (Bf3c93a0759).

    `show` used to print the item's recorded worktree and branch even after the tree and
    branch no longer exist, so a reader believed parked work was still there. An open item
    keeps the fields (a re-claim reuses them), so the truthful thing is to say they are
    recorded, not present."""
    if wt.is_dir():
        return ""
    if it.branch and R.branch_exists(c.repo, it.branch):
        return ""
    return "  (recorded, but gone: no such worktree or branch)"


def _taken(r, iid: str) -> str:
    """ " (previously taken over, first by X)" for an item `status` lists as taken over."""
    by = r.get("taken_over", {}).get(iid)
    return f" (previously taken over, first by {by})" if by else ""


def _contested_lines(r) -> list[str]:
    """B2809f4213b: the contested items, each with the command that settles it."""
    if not r.get("contested"):
        return []
    out = ["", "Contested (settle before anyone merges or completes):"]
    for c in r["contested"]:
        who = " vs ".join(x["holder"] for x in c["claims"]) or "definitions"
        out += [f"  [!] {c['id']:<12} {c['title']}  — {who}", f"      `{c['resolve']}`"]
    return out


def _waiting_lines(r) -> list[str]:
    """Agents refused files another lease holds: recorded, not polling."""
    if not r.get("waiting"):
        return []
    return ["", "Waiting for files:", *(f"  [w] {w}" for w in r["waiting"])]


def _blocked_lane_lines(r) -> list[str]:
    """Lanes ddflow's records show blocked (`services.lane_blocked`)."""
    if not r.get("blocked_lanes"):
        return []
    return ["", "Blocked lanes (waiting):", *(f"  [w] {b}" for b in r["blocked_lanes"])]


def _stranded_lines(r) -> list[str]:
    """Removed items whose lease is still live, in this clone or another (B71dedb76d2)."""
    return (
        ["", "Removed, lease still held:", *(f"  [!] {t}" for t in r["stranded"])]
        if r.get("stranded")
        else []
    )


def _health_lines(r) -> list[str]:
    """Stalled, locked or runaway lanes the watchdog found (`ddflow health`)."""
    return ["", "Health:", *(f"  [!] {h}" for h in r["health"])] if r.get("health") else []


def _yield_lines(r) -> list[str]:
    """Contended leases sitting idle: the operator's view the brief tells only the holder
    (DX-lease-yield-doctor-status)."""
    if not r.get("yields"):
        return []
    return ["", "Yield requested:", *(f"  [y] {t}" for t in r["yields"])]


def _main_lines(r) -> list[str]:
    """Main's state (`ddflow main`): one line, the red's detail only when it is red."""
    rows = r.get("main") or []
    return ["", *rows] if rows else []


def _completed_lines(r) -> list[str]:
    """The newest completions. The count is the whole queue's (`core.progress.totals`),
    never the rows a cut list holds (B6341fe42ca); a bounded list says "last N of TOTAL"."""
    if not r["done"]:
        return []
    want = r.get("completed_shown", 12)
    rows = sorted(r["done"], key=lambda x: x.completed_at)
    rows = rows[-want:] if want else rows
    n = r["totals"].counts["done"]
    out = [f"Completed (last {len(rows)} of {n}):" if len(rows) < n else "Completed:"]
    for t in rows:
        sha = f"  ({t.merged_sha[:8]})" if t.merged_sha else ""
        out.append(f"  [x] {t.id:<12} {t.title}{sha}")
    return out


def _queue_lines(r) -> list[str]:
    """Completed, in flight, ready, blocked — the four lists a person scans for."""
    out: list[str] = []
    out += _completed_lines(r)
    if r["running"]:
        out.append("")
        out.append("In flight:")
        for t in r["running"]:
            held = f"  — {t.lease.holder}{_taken(r, t.id)}" if t.lease else ""
            out.append(f"  [~] {t.id:<12} {t.title}{held}")
    out += _contested_lines(r)
    out += _blocked_lane_lines(r)
    out += _waiting_lines(r)
    out += _yield_lines(r)
    out += _health_lines(r)
    out += _stranded_lines(r)
    if r["ready"]:
        out.append("")
        out.append("Ready to start:")
        out += [f"  [ ] {t.id:<12} {t.title}{_taken(r, t.id)}" for t in r["ready"][:8]]
    out += [f"  INTERRUPTED: {note}" for note in r["interrupted"]]
    if r.get("parallel"):
        out += ["", r["parallel"]]
    if r.get("host"):
        out += [r["host"]] if r.get("parallel") else ["", r["host"]]
    if r["capped"]:
        out.append("")
        held = _first([t.id for t in r["capped"]])
        out.append(f"{cap_held(len(r['capped']), bool(r['ready']))} {r['cap']}: {held}")
    if r["blocked"]:
        out.append("")
        taken = r.get("taken_over", {})
        out.append(
            "Blocked: "
            + _first(
                [
                    f"{b.item} ({b.reason}"
                    + (
                        f"; previously taken over, first by {taken[b.item]}"
                        if b.item in taken
                        else ""
                    )
                    + ")"
                    for b in r["blocked"]
                ]
            )
        )
    return out


_SHOWN = 8


def _first(names: list[str]) -> str:
    """The first few of a list, and "..." when there are more."""
    return ", ".join(names[:_SHOWN]) + (" ..." if len(names) > _SHOWN else "")


def _recorded_line(r) -> list[str]:
    """What the project has accumulated BESIDE its queue.

    Shown only when non-empty: a project with no decisions does not need to be told it
    has none, and every unconditional line is one the reader learns to skip.
    """
    extras = []
    if r["decisions"]:
        extras.append(f"{r['decisions']} architectural decision(s)")
    if r["lessons"]:
        extras.append(f"{r['lessons']} lesson(s)")
    if r["open_bugs"]:
        extras.append(f"{r['open_bugs']} OPEN bug(s)")
    if r.get("refuted"):
        extras.append(f"{r['refuted']} gate(s) passed on refutation (`ddflow gate list --refuted`)")
    if r.get("waits"):
        extras.append(f"{r['waits']}: `ddflow digest`")
    if r.get("approvals"):
        # each request's digest and answer form: what a remote operator answers with
        named = ", ".join(
            f"{a['id']} ({a['verb']}, digest {a['digest'][:12]}, answer `{a['answer']}`)"
            for a in r.get("approvals_pending", ())
        )
        extras.append(
            f"{r['approvals']} approval request(s) waiting for the operator"
            f" (`ddflow approvals pending`){': ' + named if named else ''}"
        )
    return ["", "Recorded: " + " · ".join(extras)] if extras else []


def _warning_lines(r) -> list[str]:
    rec, findings = r["recoverable"], r["findings"]
    harness = int(r.get("harness", 0))
    if not rec and not findings:
        return [
            "",
            "Nothing looping, nothing to recover.",
            *([harness_line(harness)] if harness else []),
        ]
    out: list[str] = []
    if rec:
        salv = [x for x in rec if may_hold_work(x)]
        out.append("")
        out.append(
            f"⚠ {len(rec)} recoverable situation(s)"
            + (f", {len(salv)} may contain unsaved work" if salv else "")
            + " — `ddflow recover`"
        )
    if findings:
        out.append("")
        out.append(f"⚠ {len(findings)} loop finding(s) — `ddflow loops`")
    if harness:  # counted once, whatever else was found
        out.append(harness_line(harness))
    return out


def _status_body(d: dict, r: dict, by_tag_lines: tuple = ()) -> list[str]:
    """The prose `status` body the plain `status` and the declared `--by-tag` handler
    share: the `# repo` head, the progress head line and the section lines. The `--by-tag`
    mode passes its per-value lines (folded from the one `status` call, B-gap-log-scale)
    through, placed before the release line."""
    return [
        f"# {r['repo']}",
        "",
        f"{r['totals'].definition()} across {r['phases']} phase(s); "
        f"{r['hours']:.1f} agent-hours, {d['commits']} commit(s).",
        "",
        status_tasks_note(r["totals"]),
        *_main_lines(r),
        "",
        *_queue_lines(r),
        *_recorded_line(r),
        *_warning_lines(r),
        *by_tag_lines,
        *(["", r["release"]] if r.get("release") else []),
    ]


def cmd_status(a, c: Ctx) -> int:
    """One answer to "what is the state of this project?".

    Written for a human asking in a chat window, which is a different question from any
    of the machine views: it wants the shape of the thing, not a table.

    Split into section helpers when it moved out of `cli.py`, whose blanket `C901`
    exemption — written for `build_parser` — had been covering this function's 16
    branches too.
    """
    # Bounded by default on every surface (`[output]`, UX-output-caps); `--full` lifts it.
    out = A.status(c.repo, agent=c.requested_agent, **OC.status_args(c.repo, a))
    out = OC.from_args(c.repo, out, "status", a, wire=c.json)
    if c.json:
        emit_json(out.body())
        return out.exit
    d = out.data
    r = d["_render"]
    lines = _status_body(d, r)
    print(OC.cut_text(c.repo, "\n".join(lines), "status", a, footer=OC.footer_of(out)))
    return out.exit


def contest_block(it) -> str:
    """`show`'s CONTESTED block: each rival definition or claim, whole.

    Whole, not summarised: the point of recording a contest is that the losing side is
    not lost, and a title alone is not enough to re-file it from.
    """
    if not (it.contested or it.lease_contest):
        return ""
    lines = [f"CONTESTED — `ddflow resolve {it.id} --keep <event-id|agent>` settles it"]
    for d in it.contested:
        lines.append(f"  definition {d['event']} by {d['agent']} (lamport {d['lamport']})")
        lines.append(f"    title {d['title']!r}")
        lines += [f"    | {ln}" for ln in (d["body"] or "").splitlines()]
    for h in it.lease_contest:
        where = h["lease"].get("worktree") or "-"
        met = " and ".join(g["holder"] for g in it.lease_clashes(h)) or "none of them"
        lines.append(f"  claim {h['event']} by {h['holder']} (worktree {where}), overlapped {met}")
    return "\n".join(lines)


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _compact_line(r: dict) -> str:
    if r.get("error"):
        return f"{r['id']} UNREADABLE: {' '.join(str(r['error']).split())[:160]}"
    if not r.get("found"):
        return f"{r['id']} UNKNOWN"
    needs = ",".join(r["needs"]) or "-"
    more = ""
    if r["unmet"]:
        more += f" unmet={','.join(r['unmet'])}"
    if r["blocker"]:
        more += f" blocker={_one_line(r['blocker'], 120)!r}"
    if r["landed"]:
        more += f" landed={r['landed'][:10]}"
    return (
        f"{r['id']} [{r['kind']}] {r['state']} phase={r['phase'] or '-'} needs={needs} "
        f"holder={r['holder'] or '-'} step={r['step'] or '-'}{more} {_one_line(r['title'], 72)}"
    ).rstrip()


def cmd_show(a, c: Ctx) -> int:
    ids = list(getattr(a, "ids", None) or [])
    if not ids and not getattr(a, "compact", False):
        return _show(a, c)
    out = A.show_many(
        c.repo, [a.id, *ids], agent=c.requested_agent,
        history=bool(getattr(a, "history", False)), compact=bool(getattr(a, "compact", False)),
    )  # fmt: skip
    body = out.data["item"]
    if c.json:
        emit_json(body)
    elif getattr(a, "compact", False):
        print("\n".join(_compact_line(r) for r in body["items"]))
    else:
        for r in body["items"]:
            if r["found"]:
                _show(a, c, out=out.data["_render"]["outcomes"][r["id"]])
            else:
                print(
                    _compact_line(r)
                    if r.get("error")
                    else f"{r['id']} UNKNOWN: no such item or record"
                )
    return FAIL if body.get("errors") else OK


def cmd_bug_show(a, c: Ctx) -> int:
    """`ddflow bug show <id>`: `show`, for a bug only (the id of anything else is refused)."""
    return _show(a, c, only="bug")


def cmd_research_show(a, c: Ctx) -> int:
    """`ddflow research show <id>`: `show`, for a research note only (the id of anything
    else is refused)."""
    return _show(a, c, only="research")


def _show_handoff(it, item_data: dict) -> None:
    """Why the item is not running, one derived line (the pause note of an item an agent stepped
    away from: who, when, why, next, owed). Fenced: a pause note is another agent's words."""
    if more := item_data.get("unlanded"):
        print(f"  NOT landed: {more}")
    if why := item_data.get("why"):
        line = why["line"]
        if why["kind"] in (
            "paused",
            "released",
            "blocked",
            "lapsed",
            "stranded",
        ):  # holds another agent's words
            line = PV.fence("note", it.id, line, PV.Origin(PV.AGENT, why.get("by", "")))
        print(f"  why {line}")


def _show_worktree_and_estimate(c: Ctx, it, item_data: dict) -> None:
    if it.worktree:
        wt = R.worktree_path(c.repo, it.worktree)
        print(f"  worktree {wt} [{it.branch}]{_stale_worktree_note(c, it, wt)}")
    if plan := item_data.get("complexity_estimate"):
        print(
            f"  planning estimate {plan['lines']} changed lines ({plan['size']}, {plan['source']})"
        )


def _show(a, c: Ctx, only: str = "", out=None) -> int:  # noqa: C901 -- print dispatch, one branch per field
    if out is None:
        out = A.show(
            c.repo, a.id, agent=c.requested_agent, history=bool(getattr(a, "history", False))
        )
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return FAIL
    if only == "bug" and "bug" not in out.data["_render"]:
        print(f"{a.id} is not a bug (`ddflow show {a.id}` reads it)", file=sys.stderr)
        return REFUSED
    if only == "research" and "research" not in out.data["_render"]:
        print(f"{a.id} is not a research note (`ddflow show {a.id}` reads it)", file=sys.stderr)
        return REFUSED
    if c.json:
        emit_json(out.body("item"))
        return OK
    if "bug" in out.data["_render"]:
        print(_bug_lines(out.data["_render"]["bug"]))
        return OK
    if "research" in out.data["_render"]:
        print(_research_lines(out.data["_render"]["research"]))
        return OK
    if "record" in out.data["_render"]:
        print(_record_lines(out.data["_render"]["record"]))
        return OK
    it = out.data["_render"]["item"]
    print(f"{it.id} [{it.kind}] {it.title}\n  state {it.state}")
    if it.needs:
        print(f"  needs {', '.join(it.needs)}")
    _show_handoff(it, out.data["item"])
    blocker = out.data["item"].get("blocker")
    if blocker:
        # Who works the unmet dep, not only the dep's state (Bc19d52bc58): `next` says why
        # an item is blocked, so `show` says it too.
        print(f"  blocker {blocker['detail']}")
    if it.globs:
        print(f"  globs {', '.join(it.globs)}")
    if it.lease:
        # The lease's OWN globs: what the conflict checks and the commit hook read, which
        # an operator could otherwise only learn from the event log (Bd8038b08a1).
        held = f" on {', '.join(it.lease.globs)}" if it.lease.globs else " on no globs"
        print(
            f"  lease {it.lease.holder} ({it.lease.left_text(time.time(), c.cfg.lease.grace_s)}){held}"
            + taken_over_note(it)
        )
    _show_worktree_and_estimate(c, it, out.data["item"])
    if it.body:
        print(f"\n{it.body}\n")
    print(out.data["_render"]["gate_status"].render())
    extra = addenda_lines(out.data["_render"]["addenda"])
    if extra:
        print("\n".join(extra))
    contest = contest_block(it)
    if contest:
        print(contest)
    led = out.data["item"].get("ledger")
    if led:
        print(_ledger_lines(led))
    return OK


def _ledger_lines(led: dict) -> str:
    """The completion ledger, compact: what landed, what was skipped, what changed after."""
    lines = [
        "\n## Completion ledger"
        + (
            " (reconstructed from the log: no git facts were recorded)"
            if led["reconstructed"]
            else ""
        ),
        f"  completed {led['completed_at']} as {led['sha'] or '-'}; requirement {led['requirement']}"
        + ("; FORCED" if led["forced"] else ""),
        (
            f"  files changed {led['files_total']}, tests among them {led['tests']}"
            + (f": {', '.join(led['files'])}" if led["files"] else "")
            if led["files_known"]
            else "  files changed: UNKNOWN (no sha, or git could not list it)"
        ),
    ]
    if led["skipped_gates"]:
        lines.append(f"  gates skipped: {', '.join(led['skipped_gates'])}")
    for gate, why in (led.get("not_applicable") or {}).items():
        lines.append(f"  not applicable on the change: {gate} -- {why}")
    if led["amendments"]:
        lines.append(
            f"  amended {led['amendments']} time(s) after completion"
            + ("; the requirement text CHANGED" if led["requirement_changed_after"] else "")
        )
    return "\n".join(lines)


def _bug_opening(b: dict) -> list[str]:
    """`show`'s head for a bug: what it is, where it was found, what fixes it."""
    found = f"found {b['found_at']}" + (f" on {b['item']}" if b["item"] else "")
    lines = [f"{b['id']} [bug] {b['state']}"]
    if b.get("title"):
        lines.append(f"  title {b['title']}")
    marks = [f"{k} {b[k]}" for k in ("severity", "scope") if b.get(k) and b[k] != "project"]
    if marks:
        lines.append(f"  {'; '.join(marks)}")
    lines.append(f"  {found}")
    if b.get("tags"):
        lines.append(f"  tags {', '.join(b['tags'])}")
    if b.get("upstream_sent_at"):
        where = b.get("upstream_url") or b.get("upstream_delivery") or "upstream"
        lines.append(f"  reported upstream {b['upstream_sent_at']}: {where}")
    if b["fixing"]:
        lines.append(f"  fix task(s): {', '.join(b['fixing'])}")
    if b["mentioned_by"]:
        lines.append(f"  mentioned by: {', '.join(b['mentioned_by'])}")
    return lines


def _bug_closure(b: dict) -> list[str]:
    """How a bug was closed: by a fix (and the tests that guard it), or as invalid."""
    lines: list[str] = []
    if b["fixed_at"]:
        tests = [t for t in b["regression_tests"] or [b["regression_test"]] if t]
        lines.append(
            f"  closed {b['fixed_at']} as fixed" + ("; regression test(s):" if tests else "")
        )
        lines += [f"    {t}" for t in tests]
    if b["invalid_at"]:
        # A fix wins over an invalid closure (`Bug.resolution`): shown as what it now is.
        was = "earlier closed" if b["fixed_at"] else "closed"
        tail = " -- superseded by the fix" if b["fixed_at"] else ""
        lines.append(f"  {was} {b['invalid_at']} as invalid: {b['invalid_reason']}{tail}")
        if b["evidence"]:
            lines.append(f"    evidence: {b['evidence']}")
    if b["state"] == "stopped_failing":
        lines.append(
            f"  closed {b['stopped_at']} as stopped failing: failed at {b['failed_sha'][:12]}, "
            f"passes at {b['passed_sha'][:12]}; no fix identified"
        )
    if b.get("flaky"):
        lines.append("  flaky: it failed again after a pass, or passed on the commit it failed at")
    lines += [f"    passed on {p['sha'][:12]} (run {p['run']})" for p in b.get("passes", [])]
    return lines


def _record_lines(r: dict) -> str:
    """A decision or lesson `show` reads (B5781cde177): kind, title, status, text, and the
    command that has it whole."""
    head = f"{r['id']} [{r['kind']}] {r['title']}"
    if r.get("status"):
        head += f"\n  status {r['status']}"
    text = (r.get("text") or "").strip()
    body = f"\n  {text}" if text else ""
    lines = [f"{head}{body}\n  (`{r['whole']}` has it whole)", *addenda_lines(r)]
    return "\n".join(lines)


def _research_lines(r: dict) -> str:
    """`show`'s answer for a research note id: its question, claim and verdict, then the
    notes filed against it."""
    lines = [f"{r['id']} [research] {r['verdict']}", f"  filed {r['at']}"]
    if r.get("item"):
        lines.append(f"  on {r['item']}")
    if r.get("tags"):
        lines.append(f"  tags {', '.join(r['tags'])}")
    for key in ("question", "claim", "mechanism", "falsifier", "probe", "probe_output"):
        if r.get(key):
            lines += ["", f"{key.replace('_', ' ')}: {r[key]}"]
    if r.get("sources"):
        lines += ["", f"sources: {', '.join(r['sources'])}"]
    lines += addenda_lines(r)
    return "\n".join(lines)


def _bug_lines(b: dict) -> str:
    """`show`'s answer for a bug id: what it is, where it was found, what fixes it, and
    how it was closed."""
    lines = [*_bug_opening(b), *_bug_closure(b)]
    if b["lesson"]:
        lines.append(f"  lesson {b['lesson']}")
    lines += ["", b["summary"]]
    if b.get("repro_text"):
        lines += ["", b["repro_text"]]
    lines += addenda_lines(b)
    return "\n".join(lines)


def render_recover(out, a) -> str:
    """`recover`'s prose: every situation, flagged `!!` when it may hold work, and what to do
    with the flagged ones. Empty when there is nothing (the outcome's reason says so)."""
    found, salvageable = out.data["_render"]["found"], out.data["_render"]["salvageable"]
    harness = int(out.data["_render"].get("harness", 0))
    if not found and not OC.footer_of(out):
        return ""
    # The counts are the whole sweep's: `found` may be one page of it (`output_caps`).
    total = out.data.get("count", len(found))
    may = out.data.get("salvageable", len(salvageable))
    lines = [f"{total} recoverable situation(s); {may} may contain work:\n"]
    for r in found:
        flag = "!! " if needs_salvage(r) else "   "
        lines.append(f"{flag}{r.item}  [{r.kind}]  was: {r.holder}")
        if r.worktree:
            lines.append(f"     worktree {r.worktree}")
        lines.append(f"     {r.advice}\n")
    if salvageable:
        lines.append(
            "Entries marked !! are NOT touched automatically. Inspect, salvage (or resume), "
            "then release."
        )
    if harness:
        lines.append(harness_line(harness))
    if note := OC.footer_of(out):
        lines.append(note)
    return "\n".join(lines)


def render_rebuild(out, a) -> str:
    d = out.data
    return (
        f"rebuilt index from {d['events']} events in {d['seconds']:.2f}s "
        f"({d['items']} items, {d['lessons']} lessons)"
    )


def cmd_doctor(a, c: Ctx) -> int:
    """Everything wrong with this project, and everything worth knowing.

    The prose comes from `views/human.py`, not from here: the MCP tool returns the same
    report as its body, so a renderer in this module would mean one surface reaching into
    the other. `--json` gets the lists.
    """
    if getattr(a, "upgrade", False):
        return cmd_upgrade(a, c)
    parser, tools = sources()
    out = A.doctor(
        c.repo,
        agent=c.requested_agent,
        parser=parser,
        tools=tools,
        start_texts=start_texts,
        **doctor_history_kwargs(a),
    )
    out = OC.from_args(c.repo, out, "doctor", a, wire=c.json)
    if c.json:
        capped = ("truncated", "next") if "truncated" in out.data else ()
        keys = (
            "problems",
            "notes",
            "events",
            "items",
            "wait_cycles",
            "wait_alarms",
            "auto_order",
            *capped,
        )
        body = out.body(keys)
        if out.exit == REFUSED:
            # The agent route needs the refusal (its approval id) from the JSON, not stderr.
            body = {**body, "reason": out.reason}
        emit_json(body)
        return out.exit
    if out.exit == REFUSED:
        print(out.reason, file=sys.stderr)
        return out.exit
    print(out.data["text"])
    return out.exit


def cmd_board(a, c: Ctx) -> int:
    out = A.board(c.repo, phase=a.phase or "", agent=c.requested_agent)
    if out.exit == FAIL:  # an unknown --phase (Bc2acd426f4): said as `next` says it
        return _next_without_plan(out, c)
    out = OC.from_args(c.repo, out, "board", a, wire=c.json)
    c.out(out.data["text"], out.body())
    return OK


def cmd_render(a, c: Ctx) -> int:
    out = A.render(
        c.repo, show=getattr(a, "show", "") or "", out_dir=a.out or "", agent=c.requested_agent
    )
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return FAIL
    if out.data["show"]:
        print(out.data["text"])
        return OK
    c.out("\n".join(out.data["files"]), out.body(("files",)))
    return OK


def cmd_replay(a, c: Ctx) -> int:
    out = A.replay(c.repo, out_dir=a.out or "", verify=a.verify, agent=c.requested_agent)
    for p in out.data["problems"]:
        print(f"  ! {p}", file=sys.stderr)
    if out.data["problems"]:
        print(f"{len(out.data['problems'])} recorded commit(s) no longer resolve.", file=sys.stderr)
    for p in out.data["roundtrip"]:
        print(f"  ! {p}", file=sys.stderr)
    code = FAIL if out.data["roundtrip"] else OK
    if out.data["files"]:
        c.out(out.data["text"], out.body(("files", "roundtrip")))
        return code
    c.out(
        out.data["text"],
        {"text": out.data["text"], "files": [], "roundtrip": out.data["roundtrip"]},
    )
    return code
