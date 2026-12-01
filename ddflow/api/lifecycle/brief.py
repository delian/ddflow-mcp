"""`brief`: the session-start pack.

Part of `ddflow.api.lifecycle`, which re-exports the public names defined here."""

from __future__ import annotations

import math
import re
import time
from dataclasses import replace
from pathlib import Path

from ...core import clock
from ...core import outcome as O
from ...core import progress as PR
from ...core import provenance as PV
from ...core.budget import Budget, approx_tokens
from ...core.complexity import estimate
from ...core.measuring import is_measuring
from ...infra import fsio
from ...infra import worktree as W
from ...infra.log import reads_once
from ...infra.store import Store
from ...services import choices as CHO
from ...services import cleanup as CL
from ...services import gates as G
from ...services import inbox as IB
from ...services import lanerelease as LR
from ...services import lanerotate as LROT2
from ...services import leasebreak as LB
from ...services import leases as L
from ...services import mainwatch as MW
from ...services import searchcore as SC
from ...services import shardmarks as SM
from ...services import skills as SK
from ...services import unpushed as UNP
from ...services import upgrade_check as UC
from ...services import upgrade_notice as UN
from ...services import upgrade_start as US
from ...services import waiting as WG
from ...services.approvals import view as V
from ...services.brief_drift import block as drift_block
from ...services.export import select as export_select
from ...services.guidance import charter as CH
from ...services.guidance import inject as GI
from ...services.guidance.kinds import unreconciled_with
from ...views import markdown as render_md
from .. import resume_lanes as RL
from .._base import _load, events_of
from ..reporting import new_reports
from ..reporting.waitcycles import wait_findings, wait_report
from ..schedule_tick import lazy as _schedule_tick
from .heartbeat import _waiters
from .planning import plan_for
from .ready import DEFAULT_CHECK_RECOVERY, _unknown_phase


def _waiting_on_you(repo: Path, st, cfg, held_ids: list[str]) -> str:
    """The brief's section on who the agent holds up, "" when nobody waits.

    Two registries feed it: the deliberate `ddflow wait` registrations (a live process),
    and the standing `lease.waiting` records a refused widening left behind. The second is
    the overtake: with ``[lease].wait_queue`` off, widening onto a file a standing waiter
    asked for SUCCEEDS (there is no queue to jump), so the only trace is here -- the holder
    must be told it just overtook that waiter, not shown a silent grant
    (B-widen-over-standing-wait-silent)."""
    now = time.time()
    lines = [
        f"- {w['agent']} has waited {clock.fmt_age(w['waiting_s'])} for the files {iid} holds"
        + (f" (for {w['item']})" if w["item"] else "")
        for iid in held_ids
        for w in _waiters(repo, iid)
    ]
    lines += [
        f"- {w['holder']} has waited {clock.fmt_age(now - w['since'])} for the files {iid} "
        f"holds" + (f" (for {w['item']})" if w["item"] else "")
        for iid in held_ids
        for w in WG.waiting_for(st, cfg, iid, now)
    ]
    if not lines:
        return ""
    return (
        "\n\n## Waiting on you\n\n"
        + "\n".join(lines)
        + "\n\nFirst come, first served: the oldest gets the files the moment you let go. "
        "Claim when you are ready to edit; do not hold file globs while only gates, "
        "reviews or roborev are pending -- finish and merge, or `ddflow release` it."
    )


def _queue_block(repo: Path, st, cfg) -> str:
    """Entries waiting in the merge queue with nobody integrating, "" when all is well."""
    warn = LR.warning(repo, cfg, st)
    return f"\n\n## Merge queue\n\n{warn}" if warn else ""


def _shortened(text: str, room: int) -> str:
    """``text`` within ``room`` characters, said to be cut. Clamped: a share smaller than the
    row's own text makes ``room`` negative, and `text[:-n]` would keep nearly all of it."""
    cut = " ..."
    return text if len(text) <= room else text[: max(0, room - len(cut))].rstrip() + cut


def _paused_line(iid: str, p: dict, share: int) -> str:
    """One paused item, within ``share`` characters. All of it is fenced: the note is another
    agent's, why a commit failed is a line of hook output, and this leads the brief. Shortened
    BEFORE the fence, the row as a whole: the note comes first and gets a third, so it loses
    its end and never its start, and no field can make the row too long to keep."""
    where = f"branch {p['branch']}" if p["branch"] else "no branch"
    if p["sha"]:
        where += f" at {p['sha'][:12]}"
    left = (
        f" {p['uncommitted']} file(s) NOT committed, still in {p['worktree']}: "
        f"{p['not_committed']}."
        if p["not_committed"]  # with no count too: an unreadable tree is not a clean one
        else ""
    )
    origin = PV.Origin(PV.AGENT, p["by"])
    head = f"- {iid}, paused by {PV.clean(p['by'])} ({p['at'][:16]}): "
    room = share - len(head) - len(PV.fence("note", iid, "", origin))
    said = f"{_shortened(p['note'], room // 3)} [{where}.{left}]"
    return head + PV.fence("note", iid, _shortened(said, room), origin)


def _paused_block(st, cfg, item: str, me: str) -> str:
    """Where agents stopped (`pause`, `stop`), "" when no item waits to be resumed.

    Leads the brief: the note is the first thing the next agent should read. An item
    someone else now holds is theirs to carry on; the focused item comes first, then the
    latest. Capped in rows and, like the reports block, at half of the budget."""
    rows = sorted(
        (
            (iid == item, it.paused["at"], iid)
            for iid, it in st.items.items()
            if it.paused
            and not it.removed
            and not it.terminal
            and (it.lease is None or it.lease.holder == me)
        ),
        reverse=True,
    )
    shown = rows[: cfg.lease.pause_brief_items]
    if not shown:
        return ""
    cap = Budget(cfg.session.brief_max_tokens, "tokens").chars // 2
    share = cap // (len(shown) + 1)  # one share over for the heading and the "more" line
    lines = [_paused_line(iid, st.items[iid].paused, share) for _, _, iid in shown]
    if len(rows) > len(shown):
        lines.append(f"- {len(rows) - len(shown)} more paused: `ddflow history --kind item.paused`")
    text = "## Paused: resume here\n\n" + "\n".join(lines) + "\n\n"
    return text if len(text) <= cap else text[:cap].rsplit("\n", 1)[0] + "\n\n"


def _waits_block(log, st, cfg) -> str:
    """The standing `lease.waiting` records (who waits for whom), any deadlock or wait alarm
    among them first, "" when none."""
    waits = WG.rows(st, cfg, time.time())
    if not waits:
        return ""
    cycles, alarms = wait_report(log, st, cfg)
    stuck = wait_findings(cycles, cfg, alarms)
    return (
        "\n\n## Waiting for files\n\n"
        + "\n".join(f"- {line}" for line in [*stuck, *map(WG.line, waits)])
        + (
            "\n\nDo not poll and do not hold files you do not need: a waiter that cannot get "
            "its files releases the globs others wait for, or reports a cycle."
        )
    )


def _progress_block(log, cfg, st, held_ids: list[str]) -> str:
    """Leases of this agent that others wait for and that show no progress, and leases of
    this agent that were broken (`services.leasebreak`), "" when none."""
    events = log.read_all()
    now = time.time()
    lines = [
        f"- {LB.yield_text(v)}"
        for v in LB.verdicts(st, cfg, events, now, LB.tree_activity(log.root), log.root)
        if v.item in held_ids
    ]
    lines += [f"- {LB.notice_text(n)}" for n in LB.broken_notices(events, log.agent_id, st)]
    return "\n\n## Yield requested\n\n" + "\n".join(lines) + "\n" if lines else ""


def _contest_block(repo: Path, cfg, log, st) -> str:
    """The contested claims, the claim THIS agent lost and the events a history rewrite took
    out of a shard (Ba24a8d32ee), "" when none (B2809f4213b).

    Leads the brief: a contested item is not work anyone may merge or complete until
    `resolve` settles it, and an agent whose claim was released must hear it before it
    builds on a branch that is no longer its item's."""
    lines = []
    for it in L.contested_items(st):
        row = L.contest_row(st, cfg, it)
        lines.append(f"- {it.id} is CONTESTED: {row['summary']}. `{row['resolve']}` settles it.")
    base = cfg.worktree.base_ref or W.default_branch(W.repo_root(repo))
    for iid, lost in sorted(L.lost_contests(log, log.agent_id).items()):
        it = st.items.get(iid)
        if it is None or it.removed or it.terminal:
            continue
        where = f"; branch {lost['branch']}" if lost["branch"] else ""
        if lost["branch"] and W.branch_exists(repo, lost["branch"]):
            r = W.git(repo, "rev-list", "--count", f"{base}..{lost['branch']}")
            n = r.out.strip() if r.ok and r.out.strip().isdigit() else "some"
            where = (
                f"; branch {lost['branch']} has {n} commit(s) not on {base}: "
                "keep it with git or port it"
            )
        lines.append(
            f"- your claim on {iid} was released: lost the contest to {lost['winner']}{where}."
        )
    out = "## Contested claims\n\n" + "\n".join(lines) + "\n\n" if lines else ""
    gone = SM.lost(repo, log)  # Ba24a8d32ee: events a history rewrite took out of a shard
    if gone:
        out += "## Lost events\n\n" + "\n".join(f"- {g.render()}." for g in gone) + "\n\n"
    return out


def _rules_block(governing, *, charter: str = "") -> str:
    """The project's rules that govern the item's files, one fenced line each, "" for none.
    With the charter, a rule that applies to all work and that the charter LISTS is left to
    it (its line is there); the text is `ddflow rule show`, or the claim. One the charter had
    to cut keeps its text here. A PINNED rule keeps its whole text here too:
    the charter names it, this hands it over."""

    rules = governing.records("rule")
    if charter:
        named = CH.listed(charter)
        rules = [r for r in rules if not GI.always(r) or GI.pinned(r) or r.id not in named]
    if not rules:
        return ""
    return "\n".join(
        "- "
        + PV.fence(
            "rule", r.id, f"**{r.title}** — {r.body}" if r.title else r.body, GI.origin_of(r)
        )
        for r in rules
    )


def _flag_unreconciled(d, rivals: dict[str, list[str]]):
    """B0dcccd8594: a decision written without seeing another on the same files is not yet a
    settled rule, and the brief says so where it says 'binding'. A copy, so the state is not
    touched; the flag rides in the title, which the view already prints."""
    if d.id not in rivals:
        return d
    flag = (
        f"[UNRECONCILED with {', '.join(rivals[d.id])}: written without seeing each other; "
        "ask which holds, then `ddflow decision supersede <old> --by <new>`] "
    )
    return replace(d, title=flag + d.title)


def _governing(cfg, st, item: str, rules: str, *, charter: str = "") -> tuple[list, str]:
    """The decisions that govern the item, ranked by the one injection path (pinned first,
    then enforcement, scope specificity and priority), and the rules text with the project's
    own rules that govern its files LEADING it (the pointer line follows, so a trim from
    the bottom reaches the pointer first).

    The brief stays inside ``session.brief_max_tokens`` (B1472311a63), so what the other
    doors guarantee -- pinned guidance never trimmed -- holds here as order: pinned leads its
    section, and a section is cut from the bottom."""
    if not (item and item in st.items):
        return [], rules
    found = GI.for_item(cfg, st, item)
    block = _rules_block(found, charter=charter)
    rivals = unreconciled_with(st)
    decisions = [_flag_unreconciled(st.decisions[r.id], rivals) for r in found.records("decision")]
    return decisions, (block + "\n\n" + rules).strip() if block else rules


_REFUTED_SHOWN = 5


def _refuted_line(st) -> str:
    """The gates of unfinished items passed on refutation (D-unify 5), or "": a pass the
    operator may spot-check is not left for the agent to find out. Finished items are listed
    by `ddflow gate list --refuted`, not repeated in every brief."""
    rows = [r for r in G.refuted_passes(st) if r["state"] not in ("done", "abandoned")]
    if not rows:
        return ""
    shown = ", ".join(f"{r['item']}.{r['gate']}" for r in rows[:_REFUTED_SHOWN])
    more = f" (+{len(rows) - _REFUTED_SHOWN} more)" if len(rows) > _REFUTED_SHOWN else ""
    return "\n" + (
        f"Passed on refutation, not yet completed: {shown}{more}. Flagged for the operator's "
        f"spot-check: `ddflow gate list --refuted`."
    )


def _operator_lines(st, cfg, *, agent: str = "") -> str:
    """What waits on or is flagged for the OPERATOR: gates passed on refutation, approval
    requests (RA-cli)."""
    pending = V.pending_line(st, cfg=cfg, now=time.time(), agent=agent)
    return _refuted_line(st) + ("\n" + pending if pending else "")


def _upgrade_notices(repo: Path, log, cfg, st, agent: str) -> str:
    """The upgrade lines that lead a brief, "" when none is due. The notice is first said
    once per version on this machine (D-upgrade-auto-check, D-self-upgrade 2) and then
    repeated by each brief until the project is upgraded: FIRST, so the hook, `ddflow brief`
    and `ddflow_brief` all lead with it whichever is asked first. This ddflow was upgraded
    (or the start report), then a newer release is out (proposed, never installed)."""
    if is_measuring():  # said once per version: a count must not use it up
        return ""
    notice = US.take_for_brief(repo, st)
    if not notice:
        notice = UN.line(repo, log, cfg, st, agent=agent)
        US.keep_notice(repo, notice)  # a hook-only path has no start report: repeat while behind
    release = UC.proposal(repo, cfg, consume=True)
    return "\n\n".join(x for x in (notice, release) if x)


def _sweep_finished(
    repo: Path, cfg, log, st, callers: tuple[Path | None, ...], *, dry_run: bool = False
) -> None:
    """Remove the leftover worktrees of done, abandoned and removed items finished long enough
    ago (B4757c428f4): `merge`, `abandon` and `remove` keep a tree their caller stood in. Best effort:
    a session start must never fail on housekeeping. Not while `doctor` only counts the brief.
    `dry_run` skips it entirely: a hook probe must not reach this write path."""
    if is_measuring():
        return
    try:
        if not dry_run and _sweep_due(repo, cfg):
            # the ATTEMPT is stamped: a sweep that raises is not retried per call
            _sweep_stamp(repo)
            CL.sweep_finished(repo, cfg, log, st, callers=callers)
    except Exception:
        pass


def _sweep_stamp_path(repo: Path) -> Path:
    return Path(repo) / ".ddflow" / "local" / "sweep-finished.last"


def _sweep_due(repo: Path, cfg, *, now: float | None = None) -> bool:
    """Is it time for the brief to sweep? At most once per ``worktree.sweep_interval_s``
    (PS-git-batch: the sweep dropped 96 branches in 17 s on every brief). The time of the last
    ATTEMPTED sweep is a derived, local stamp (``.ddflow/local/sweep-finished.last``), written
    before the sweep so one that raises (an expensive failing sweep) is retried after the
    interval, not on every brief; losing the stamp costs one early sweep. Interval 0 sweeps on every brief, as before."""
    every = cfg.worktree.sweep_interval_s
    now = time.time() if now is None else now
    if every <= 0:
        return True
    try:
        last = float(_sweep_stamp_path(repo).read_text().strip())
    except (OSError, ValueError):
        return True  # no stamp, or a torn one: sweep now
    return not math.isfinite(last) or now - last >= every  # "nan" is a torn stamp too


def _sweep_stamp(repo: Path) -> None:
    stamp = _sweep_stamp_path(repo)
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        fsio.replace_text(stamp, f"{time.time()}\n", fsync=False)
    except OSError:
        pass  # a stamp that cannot be written only means the next brief sweeps too


def _planning_estimate(state, item: str, cfg) -> str:
    current = state.items.get(item)
    if current is None or not current.is_work:
        return ""
    plan = estimate(current, model=cfg.metrics.planning_model())
    if plan is None:
        return ""
    return f"Planning estimate {plan.lines} changed lines ({plan.size}, {plan.source}).\n\n"


def _under_resume(text: str, reports_block: str, contest_text: str, undecided: str) -> str:
    """``text`` with the leading blocks under the RESUME slice: the new-reports, contest and
    Open-workflow-choices blocks go right before the one `# ddflow brief` heading the view
    emits, not above the slice, so a restarted session still sees recoverable work first
    (B-brief-choices-above-resume). The insertion is anchored to the last exact
    `# ddflow brief` line OUTSIDE a code fence, not the first `# ddflow brief` prefix -- a
    `## ddflow brief` inside RESUME, a fenced `# ddflow brief`, or a line that only starts
    with it would otherwise match -- and Review feedback is prepended later."""
    lead = reports_block + contest_text + (undecided + "\n" if undecided else "")
    if not lead:
        return text
    head = "# ddflow brief"
    at = _last_heading_line(text, head)
    if at < 0:
        return lead + text  # no exact H1 line (or it is the first line): keep the blocks
    return text[:at] + lead + text[at:]


_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}(?![^`]*`)|~{3,})")


def _fence_closes(line: str, open_marker: str) -> bool:
    """True when ``line`` closes a fence opened by ``open_marker`` (same char, at least as
    long -- a shorter same-char line inside a longer fence is content, not a close)."""
    ch = open_marker[0]
    m = re.match(r"^ {0,3}(" + re.escape(ch) + r"{3,})\s*$", line)
    return bool(m) and len(m.group(1)) >= len(open_marker)


def _last_heading_line(text: str, head: str) -> int:
    """Offset of the LAST exact ``head`` line that is not inside a Markdown code fence.

    The view emits ONE `# ddflow brief` H1 as its own line (briefing.head), after any
    RESUME slice. A RESUME-quoted or fenced `# ddflow brief` above OR below the H1 is
    body text, not the anchor -- ``rfind`` on the raw line let a Work-note example whose
    code block repeats the heading after the H1 steal the anchor (grok + deepseek critic),
    and a line that only STARTS with it (a `# ddflow brief ...` note) is not the H1.
    Fences are tracked the way Markdown delimits them: ``` and ~~~ both delimit, and a
    fence closes only on a same-char fence at least as long, so a shorter fence line
    inside a longer fence is content. A fence is indented at most three spaces; a
    backtick opener whose info string contains a backtick is not a fence (a tilde
    opener takes any info string).
    """
    at = -1
    fence: str | None = None
    i = 0
    for line in text.split("\n"):
        if fence is None:
            m = _FENCE_OPEN.match(line)
            if m is not None:
                fence = m.group(1)
            elif line == head:
                at = i
        elif _fence_closes(line, fence):
            fence = None
        i += len(line) + 1
    return at


def _localized(st) -> bool:
    """Whether `localize` re-timed any lease of ``st`` (another clone's, first seen here)."""
    return any(
        getattr(it.lease, "_localized", False) for it in st.items.values() if it.lease is not None
    )


@reads_once  # the log is read from disk ONCE for the whole pack (B7d27cdbbcf)
def brief(
    repo: Path,
    *,
    item: str = "",
    phase: str = "",
    check_recovery: bool = DEFAULT_CHECK_RECOVERY,
    agent: str = "",
    called_from: Path | None = None,
    shell_cwd: Path | None = None,
    dry_run: bool = False,
) -> O.Outcome:
    """The budgeted reading pack: what to do next, and what governs it.

    Decisions reach the agent by GLOB rather than by search — the whole point is that they
    arrive without its having to suspect they exist.

    `dry_run` skips the sweep housekeeping (`_sweep_finished` writes `worktree.removed`
    events and removes leftover trees): a hook probe over the brief must not mutate.
    """

    log, cfg, loaded = _load(repo, agent)
    store = Store(repo, cfg)
    # `ensure` returns the state RAW (a lease of another clone timed by its claimant's clock),
    # which `_load` then localizes. When no lease was localized the two are the same state, so
    # the one fold `_load` made serves both (the store still checks it is the log's NOW).
    clean = not _localized(loaded)
    st = store.ensure(
        log, folded=loaded if clean else None, folded_from=events_of(loaded) if clean else None
    )
    _schedule_tick(repo, via="brief", agent=agent, loaded=(log, cfg, loaded), dry_run=dry_run)
    _sweep_finished(repo, cfg, log, st, (called_from, shell_cwd), dry_run=dry_run)
    if unknown := _unknown_phase(st, phase):  # as `next` refuses it (Bc2acd426f4)
        return O.failed("brief", unknown, phase=phase, text="")
    inbox_text = IB.brief_block(repo, cfg, log.agent_id, dry_run=dry_run)
    p = plan_for(repo, log, cfg, st, purpose="view", phase=phase)
    # What THIS agent holds comes before what anyone may take (B226d8db6e8): the top
    # ready item was headed "Current" for an agent that had just claimed another one --
    # it is the queue's pick, not the agent's work. Most recent claim first.
    held = sorted(
        (
            (lease.acquired_at, iid)
            for iid, lease in st.active_leases(time.time(), cfg.lease.grace_s).items()
            if lease.holder == log.agent_id and not st.items[iid].removed
        ),
        reverse=True,
    )
    held_ids = [iid for _, iid in held]
    item_arg = item  # what the caller named, before the held or suggested item fills it in
    suggested = False
    if not item and held_ids:
        item = held_ids[0]
    elif not item and p.ready:
        item = p.ready[0].id
        suggested = True

    query = ""
    if item and item in st.items:
        target = st.items[item]
        query = f"{target.title} {target.body} {' '.join(target.tags)}"
    lessons = (
        SC.search_table(store, "lessons", query, cfg.session.brief_lesson_count) if query else []
    )

    project_skills = SK.relevant(repo, query) if query else []

    rules = ""
    for candidate in ("AGENTS.md", "CLAUDE.md", ".ddflow/RULES.md"):
        if (repo / candidate).is_file():
            rules = f"See `{candidate}` (loaded separately by your agent)."
            break

    recovery = L.scan(log, cfg, repo, state=loaded, view=True) if check_recovery else []
    live = sorted(
        (m for m in st.memories.values() if m.live),
        key=lambda m: (m.origin_at or m.at, m.at),
        reverse=True,
    )

    reports_block = ""
    if item and item in st.items and st.items[item].lease:
        reports_block = render_md.new_reports_block(
            item, new_reports(st, item, st.items[item].lease.acquired_at)
        )
        # The block is prepended to a budgeted brief: it may take at most half of it, so a
        # small `brief_max_tokens` still leaves the head of the brief itself.
        cap = Budget(cfg.session.brief_max_tokens, "tokens").chars // 2
        if len(reports_block) > cap:
            reports_block = reports_block[:cap].rsplit("\n", 1)[0] + "\n\n"

    # Every prepended block consumes part of the normal brief budget (B1472311a63).
    undecided = CHO.brief_block(cfg)
    contest_text = _contest_block(repo, cfg, log, st)
    paused_text = _paused_block(st, cfg, item, log.agent_id)
    lanes_text = RL.brief_block(repo, log, cfg, st, p, recovery, (item_arg, held_ids), dry_run)
    reports_block += _planning_estimate(st, item, cfg)
    prepended = (
        inbox_text
        + paused_text
        + (lanes_text + reports_block + (undecided + "\n" if undecided else "") + contest_text)
    )
    # The charter is clamped to the room the prepended blocks leave, as the view's budget is.
    charter = CH.block(st, cfg, reserve=render_md._approx_tokens(prepended) if prepended else 0)
    decisions, rules = _governing(cfg, st, item, rules, charter=charter)

    text = render_md.brief(
        st,
        cfg,
        p,
        loops=[f for f in PR.detect(log.read_all(), st, cfg) if f.item == item] if item else [],
        repo=repo,
        item=item,
        lessons=lessons,
        skills=project_skills,
        rules=rules,
        charter=charter,
        # All of it: the view ranks and counts (B20e103326b). Filtering on `salvageable`
        # dropped `stale_running` (False) and unmeasurable trees (None) -- the most
        # dangerous leftovers -- and the clean ones without a word.
        recovery=recovery,
        decisions=decisions,
        memories=live,
        held=held_ids,
        suggested=suggested,
        # views/markdown.py still has its own estimate until it moves onto core.budget
        # (B-uni-context-pack.2-pack): the same value, `max(1, len // 4)`.
        reserve=render_md._approx_tokens(prepended) if prepended else 0,
        agent=log.agent_id,
    )
    text = lanes_text + _under_resume(text, reports_block, contest_text, undecided)
    if p.finished:  # B28268eba1a: else only `doctor` ever said a phase was done
        text += "\n## Finished phases to close\n" + p.close_note() + "\n"
    text += _waiting_on_you(repo, st, cfg, held_ids)
    text += _waits_block(log, st, cfg)
    text += _queue_block(repo, st, cfg)
    text += UNP.block(repo, st, cfg)
    text += _progress_block(log, cfg, st, held_ids)

    if line := export_select.brief_line(st, cfg):  # an agent-enabled document nobody has seen
        text += "\n" + line
    # The lane-rotation hint (TE-context-caps): fire the same advice doctor/health carries
    # here, for the lane's wake brief, the moment an agent's measured context passes the
    # threshold (silent while it is unknown -- B-gap-spend is the feed).
    if hint := LROT2.brief_hint(cfg):
        text += "\n" + hint
    text += _operator_lines(st, cfg, agent=log.agent_id)
    if notice := _upgrade_notices(repo, log, cfg, st, agent):
        text = notice + "\n\n" + text
    if item and item in st.items:
        pr = st.items[item].pr
        if pr is not None and pr.review == "changes_requested" and pr.feedback:
            # FIRST, not appended: this is why the item is back, and an agent that fixes
            # something other than what the reviewer asked for starts another round.
            text = (
                f"## Review feedback on {item} (round {pr.rounds}, {pr.url})\n\n"
                f"Address this, commit, then `ddflow merge {item}` again -- it updates the "
                f"same request.\n\n{pr.feedback}\n\n" + text
            )
    # What the agent may have wrong about the code: the base moved, or the task text is older.
    text = drift_block(repo, cfg, st, log.read_all(), item, dry_run=dry_run) + text
    text = MW.brief_block(repo, cfg, st) + text
    text = inbox_text + paused_text + text  # delivery and queue warnings come first
    return O.ok(
        "brief",
        brief=text,
        text=text,
        item=item,
        #: Whether `item` is the agent's work (False) or only the queue's pick (True).
        suggested=suggested,
        held=held_ids,
        ready=[i.id for i in p.ready],
        approx_tokens=approx_tokens(text),
    )
