"""The brief's current, ready, decision, job, memory, lesson and skill sections. (split from briefing.py, r-small-files)."""

from __future__ import annotations

import textwrap
from pathlib import Path

from ....config import Config
from ....core import clock
from ....core import provenance as PV
from ....core.model import State
from ....core.schedule import Plan
from ....core.tier import tier_of
from ....infra.worktree import load_path
from ....services import jobs as J
from ....services import lesson_snippet as LS
from ....services.completion import changed_paths, readme_report
from ....services.gates import (
    load_gates,
    local_command_notes,
    not_applicable,
    required_gates,
)
from ....services.pipeline_diff import effective_pipeline


def _brief_current(
    out: list[str],
    state: State,
    cfg: Config,
    item: str,
    repo: Path | None = None,
    *,
    held: list[str] | None = None,
    suggested: bool = False,
    loops: list | None = None,
) -> None:
    """The item this brief is about. "Current" only when it is the agent's own -- named
    with `--item` or held under its lease; the queue's top pick for an agent holding
    nothing is "Suggested next", because calling it Current told an agent it was working
    on something it never claimed (B226d8db6e8)."""
    it = state.items.get(item)
    if not it:
        return
    held = held or []
    if len(held) > 1:
        out += [
            f"You hold {len(held)} leases: " + ", ".join(f"`{h}`" for h in held) + ". "
            "The most recent claim is below; `ddflow brief --item <id>` for another.",
            "",
        ]
    heading = "Suggested next" if suggested else "Current"
    out += [f"## {heading}: {it.id} — {it.title}", ""]
    if suggested:
        out += ["_You hold no lease. This is the top ready item: `ddflow claim` it first._", ""]
    out.append(
        f"- kind `{it.kind}` · state `{it.state}`"
        + (f" · held by `{it.lease.holder}`" if it.lease else "")
    )
    if it.reopened:
        last = it.reopened[-1]
        out += [
            f"- **REOPENED by verification** ({clock.fmt_date(last['at'])}, {len(it.reopened)}x): "
            f"{last['reason']}",
            *[
                f"  - [{c.get('status', '?')}] {c.get('id', '?')}: {c.get('detail', '')}"
                for c in last["claims"][:5]
            ],
            "  _Its earlier gates were cleared: re-do the work and re-run them._",
        ]
    tier = tier_of(it.tags)
    if tier:
        out.append(f"- tier `{tier}` (advisory: the model to dispatch a subagent on)")
    if it.needs:
        out.append("- needs: " + ", ".join(f"`{n}`" for n in it.needs))
    if it.globs:
        out.append("- writes: " + ", ".join(f"`{g}`" for g in it.globs))
    if it.worktree:
        # Resolved for display: a relative path is portable in the LOG and ambiguous in
        # a brief, where the reader is about to `cd` to it.
        out.append(
            f"- worktree: `{load_path(repo, it.worktree) if repo else it.worktree}`"
            f" on `{it.branch}`"
        )
    required = required_gates(cfg)
    pipe = effective_pipeline(repo, cfg, it)
    off = (
        not_applicable(
            it,
            pipe,
            load_gates(repo, cfg),
            required=required,
            diff=lambda: changed_paths(repo, it),
        )
        if repo is not None
        else {}
    )
    todo = [g for g in pipe if g not in off and not it.gate_satisfied(g, g in required)]
    # Before `gates remaining`: a squeezed brief trims from the bottom, and this is the
    # line that must not be the first to go.
    for g, note in local_command_notes(it, [(g, it.gate_outcome(g)) for g in pipe]).items():
        out.append(f"- {g} {note}")
    out.append("- gates remaining: " + (" → ".join(todo) if todo else "none — ready to complete"))
    if repo is not None and not suggested:
        readme = readme_report(state, cfg, item, repo=repo)
        if readme:
            out.append(f"- docs: {readme}")
    for f in loops or []:
        if f.item == item and f.kind == "repeated_failure":
            out.append(f"- {f.render()}")
    if it.body:
        out += ["", textwrap.indent(it.body.strip()[:700], "> ")]
    out.append("")


def cap_held(n: int, others_ready: bool) -> str:
    """ "N more are ready but held by" -- or, with nothing else ready, "N are ready but
    held by": "more" after "Nothing ready" read as a contradiction."""
    return f"{n} {'more ' if others_ready else ''}{'is' if n == 1 else 'are'} ready but held by"


#: How many cap-held ids the brief names before "...".
_CAPPED_SHOWN = 8


def _brief_ready(out: list[str], plan: Plan) -> None:
    out += ["## Ready now", ""]
    if plan.ready:
        for r in plan.ready:
            out.append(
                f"- **{r.id}** — {r.title}"
                + (f" [tier:{tier_of(r.tags)}]" if tier_of(r.tags) else "")
                + (f" (writes {', '.join(r.globs)})" if r.globs else "")
            )
        if len(plan.ready) > 1:
            out += [
                "",
                f"These {len(plan.ready)} are independent: they can run in parallel worktrees.",
            ]
    else:
        out.append("_Nothing ready._")
    if plan.parallel_line:
        out += ["", plan.parallel_line]
    if plan.capped:
        # Ready in every sense but the cap: listed apart from "Blocked", where six lines
        # of dependency waits buried them and a reader concluded only the ready few
        # could ever start (Bdcce70d036).
        shown = ", ".join(f"`{i}`" for i in plan.capped[:_CAPPED_SHOWN])
        more = " ..." if len(plan.capped) > _CAPPED_SHOWN else ""
        n = len(plan.capped)
        out += ["", f"{cap_held(n, bool(plan.ready))} {plan.cap_note}: {shown}{more}"]
    blocked = [b for b in plan.blocked if b.item not in set(plan.capped)]
    if blocked:
        out += ["", "## Blocked (and why)", ""]
        out += [f"- `{b.item}` — {b.reason}: {b.detail}" for b in blocked[:6]]


#: How much of a decision's text the brief quotes; `ddflow decision show` has the rest.
BRIEF_DECISION_CHARS = 280


def _brief_decisions(out: list[str], decisions: list) -> None:
    """Architectural decisions governing the current item's files.

    Placed ABOVE lessons on purpose: a decision is binding and a lesson is advice, and
    an agent skimming a brief should meet the binding thing first. Surfaced by glob
    match rather than by search, so a decision reaches whoever is about to write the
    code it governs without their having to suspect it exists.
    """
    if not decisions:
        return
    out += [
        "",
        "## Architectural decisions governing these files",
        "",
        "_Binding unless the operator says otherwise. A superseded decision names "
        "its replacement — follow the replacement._",
        "",
    ]
    if any(len(d.decision) > BRIEF_DECISION_CHARS for d in decisions):
        out += [
            f"_Each is cut at {BRIEF_DECISION_CHARS} characters: `ddflow decision show <id>` "
            "for the whole of one._",
            "",
        ]
    for d in decisions:
        # The title and decision are somebody's words: fenced as data, with who recorded
        # them. A decision keeps its status whoever wrote it (D-lean-and-trusted, 3);
        # `trust=` says whether that was the operator. Cut BEFORE fencing (B1472311a63):
        # one decision ran to 2301 characters, half the whole brief's budget.
        text = d.decision
        if len(text) > BRIEF_DECISION_CHARS:
            text = text[:BRIEF_DECISION_CHARS].rsplit(" ", 1)[0] + " …"
        line = "- " + PV.fence("decision", d.id, f"**{d.title}** — {text}", PV.decision_origin(d))
        if d.superseded_by:
            line += f"  ⚠ SUPERSEDED by {d.superseded_by}"
        out.append(line)
        if d.alternatives:
            out.append(
                "  - rejected: "
                + PV.fence("decision", d.id, d.alternatives[:160], PV.decision_origin(d))
            )


#: How many of other items' jobs on another host every brief lists in full, and how many
#: of their exited or killed jobs a brief about NO item (nothing held, nothing ready)
#: lists; the rest of each collapse to one count line. A brief about an item -- named,
#: held or suggested -- lists none of the exited or killed ones.
BRIEF_OTHER_JOBS = 5


def _brief_jobs(out: list[str], state: State, item: str = "", agent: str = "") -> None:
    """Long-running jobs nobody has recorded as ended, with their LIVE status.

    Right after recovery: a job still running is the most expensive thing to restart by
    accident, and one that died unrecorded is work to collect or redo -- both are what
    the next session must know before it picks anything up.

    Bounded (B8114a8b531): a job running here, every job of the item the brief is
    about and every job the brief's own ``agent`` started (B1472311a63) are listed in
    full. Other items' jobs on another host (they may be running,
    nothing here can tell) are listed up to ``BRIEF_OTHER_JOBS``, newest first; their
    exited or killed jobs -- dozens, in a long-lived project -- are listed only by a brief
    about no item, and the rest of each kind collapse to one count line. Listed one by
    one they filled the whole token budget ahead of the item's own section, and the
    brief was cut before it said anything about the item.
    """
    pending = [j for j in state.jobs.values() if not j.ended_at]
    if not pending:
        return
    shown: list = []
    remote: list = []  # other items' jobs on another host: may be running
    stale: list = []  # other items' jobs that exited or were killed
    for j in sorted(pending, key=lambda x: x.started_at):
        s = J.status(j)
        if s.state == "running" or (item and j.item == item) or (agent and j.by == agent):
            shown.append((j, s))
        else:
            (remote if s.state == "elsewhere" else stale).append((j, s))
    keep_stale = 0 if item else BRIEF_OTHER_JOBS
    for bucket, keep in ((remote, BRIEF_OTHER_JOBS), (stale, keep_stale)):
        shown += bucket[len(bucket) - min(keep, len(bucket)) :]  # the newest `keep`
    # The item's own jobs first, then the agent's own: when the section is cut to its
    # share, the end goes first.
    shown.sort(
        key=lambda js: (
            not (item and js[0].item == item),
            not (agent and js[0].by == agent),
            js[0].started_at,
        )
    )
    out += ["## Long-running jobs", ""]
    for j, s in shown:
        tail = {
            "running": "WAIT for it; do not start it again",
            "exited": "collect its result, then `ddflow job end`",
            "gone": "it was killed: find out why before restarting",
            "elsewhere": "check it on that host",
        }.get(s.state, "")
        out.append(f"- **{j.item}** `{j.id}` — {s.state.upper()}: {s.detail}. {tail}")
    if hidden := len(remote) - min(BRIEF_OTHER_JOBS, len(remote)):
        out.append(
            f"- _{hidden} more job(s) of other items on other hosts (they may be running): "
            "`ddflow job list` shows them; check each on its host before restarting it._"
        )
    if hidden := len(stale) - min(keep_stale, len(stale)):
        whose = "other items'" if item else "older"
        out.append(
            f"- _{hidden} more unended job(s) ({whose}, exited or killed): `ddflow job list` "
            "shows them; `ddflow job end` records each one collected._"
        )
    out.append("")


def _brief_memories(out: list[str], memories: list) -> None:
    """Operational facts about this machine and repository, newest first.

    After the binding decisions and before the advice: a memory is what the source
    projects' agents were required to read FIRST every session ("this box has 8 H200s",
    "a uniform-zero eval usually means a sidecar 404"), and it costs the next agent a day
    to re-learn one. Said to be partial when it is, so a truncated list is not read as
    the whole store.
    """
    if not memories:
        return
    out += ["", "## Operational memory", "", "_Facts about this machine and repository._", ""]
    for m in memories:
        when = clock.fmt_date(m.origin_at or m.at)
        fenced = PV.fence("memory", m.id, m.text, PV.memory_origin(m))
        out.append(f"- {fenced}  `[{m.id}{' ' + when if when else ''}]`")


def _brief_lessons(out: list[str], cfg: Config, lessons: list[dict], state: State) -> None:
    if not lessons:
        return
    out += [
        "",
        "## Lessons that bear on this task",
        "",
        "_Ranked against the task text, not by recency._",
        "",
    ]
    for ls in lessons:
        rule = LS.snippet(ls, cfg.lessons.snippet_chars)
        rec = state.lessons.get(ls.get("id", ""))
        origin = PV.lesson_origin(rec) if rec else PV.Origin(PV.UNKNOWN)
        out.append(
            "- "
            + PV.fence("lesson", ls.get("id", ""), f"**{ls.get('title', '')}** — {rule}", origin)
        )


def _brief_skills(out: list[str], skills: list) -> None:
    if not skills:
        return
    out += [
        "",
        "## Project skills and rules that bear on this task",
        "",
        "_The project's own; ranked against the task text. Read the file, do not rely on this line._",
        "",
    ]
    out += [e.line() for e in skills]
