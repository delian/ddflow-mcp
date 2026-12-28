"""`ddflow lanes`: the lane ledger, a lane's brief and the advisor; `lanes approve` a person's act.

The state/brief/advise/fleet/resume views are read-only: nothing in them writes an event,
starts a process or opens a socket. `lane_template_approve` (view ``approve``) is the one
write -- a PERSON approving a lane template -- which records an approval event and nothing else.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from ..adapters import proc as PROC
from ..adapters import procscan as PS
from ..core import outcome as O
from ..infra import worktree as W
from ..services import approval as AP
from ..services import coordinator_view as CV
from ..services import fleet as FR
from ..services import harnessreg as HR
from ..services import hostline as HL
from ..services import lane_blocked as LBL
from ..services import lanes as LN
from ..services import suitelock as SL
from ..services.approvals import consume as CN
from ..services.gates import running
from ..services.lanes import auth as AU
from ..services.lanes import ended as EN
from ..services.lanes import external as EXT
from ..services.lanes import launch_template as T
from ..services.lanes import lead as LD
from ..services.lanes import registry as LREG
from ..services.lanes import roster as RO
from ..services.lanes import wakers as WK
from ..services.lanes.redraw import watch as _watch
from ..services.swarm import lanehooks as LH
from ..services.swarm import projectplugin as PP
from ._base import _load
from .fleet import fleet_view
from .lanes_directive import brief_section, lane_directive
from .lanes_log import NO_ARGS, lanes_log
from .lanes_parking import VIEWS as PARK_VIEWS
from .lanes_parking import outcome as park_outcome
from .lanes_pty import lanes_pty
from .lifecycle.planning import limit_now, plan_for
from .reporting.waitcycles import wait_moves, wait_report
from .resume_lanes import resume_plan
from .setup import hooks_plugin as HP

#: Every view `lanes()` answers (the declared surface lists all but `lease`, an internal one).
VIEWS = (
    *PARK_VIEWS,
    "log",
    "pty",
    "directive",
    "ended",
    "lease",
    "coordinator",
    "approve",
    "lead",
    "resume",
    "fleet",
    "advise",
    "brief",
    "state",
)
#: What no event can tell: said under the table, so its absence is not read as "all well".
NOT_VISIBLE = (
    "Not visible to ddflow: a harness permission prompt, and whether a quiet lane is stuck or busy."
)
#: The agent the plan is computed for: nobody, so every live lease is another lane's.
NOBODY = "\0lanes"


def _lead_text(ledger, roster, st, at: float, agent: str, max_asks: int, repo: Path) -> str:
    """The lead rollup: the capped lane table with every lane's honest ETA, then its inbox.

    ``roster.shown`` is the capped display; ``ledger`` is the full pool the ETA reads, so the
    row cap never hides a lane that should lead (it is a display limit, not a selection one)."""
    text = LD.summary(roster.shown, st, at, footer=roster.footer, eta_over=ledger)
    if not agent:
        return text
    msgs = LD.pending(repo, agent)
    if not msgs:
        return text
    shown = msgs[:max_asks] if max_asks > 0 else []
    rows = [
        f"  {'ask' if m.reason == 'message' else m.reason} {i}. from "
        f"{LD.safe(m.sender) or 'a lane'}"
        + (f" about {LD.safe(m.item)}" if m.item else "")
        + ": "
        + m.text.replace("\n", " ")[:200]
        for i, m in enumerate(shown, 1)
    ]
    head = f"your inbox ({len(msgs)}):"
    if not rows:
        head += f" all {len(msgs)} held (lanes.advise_max is 0)"
    elif len(shown) < len(msgs):
        head += f" ({len(msgs) - len(shown)} more not shown)"
    body = "\n".join(rows)
    return text + "\n\n" + head + ("\n" + body if body else "")


def _lead_outcome(
    ledger, roster, st, at: float, agent: str, cfg, repo: Path, data: dict
) -> O.Outcome:
    """`view=lead`: the summary text (the lanes are in ``data``), exit 2 with no lanes, else ok."""
    data.update(roster.counts())
    data["text"] = _lead_text(ledger, roster, st, at, agent, cfg.lanes.advise_max, repo)
    if not roster.shown:
        return O.nothing("lanes", "no lanes active in the window", **data)
    return O.ok("lanes", **data)


#: Said with every refusal of `lanes approve`: the route is for agents, a person needs none.
PERSON = (
    " A person at their own terminal needs no id: `ddflow lanes approve <name>` with no "
    "--approval records the approval directly."
)


def _stamp(log, cfg, canon_of, agent: str, approval: str, note: str):
    """None for a person; for an agent the stamp of the operator's approval of exactly this
    act, or the refusal that names the route (`--approval request` files the ask, the operator
    answers it in chat, `--approval ID` spends it). ``canon_of(agent)`` builds the canonical
    command, so the request shows what is approved and binds its current digest."""
    why = AP.agent_marker(agent)
    if not why:
        return None
    decision = CN.operator_gate(log, cfg, canon_of(log.agent_id), approval_id=approval, reason=note)
    if decision.ok:
        return decision.stamp
    return O.refused(
        "lanes.approve",
        AP.refusal(why) + " " + decision.message + PERSON,
        approval=decision.ask_id,
    )


def lane_template_approve(
    repo: Path,
    name: str,
    cfg,
    log,
    st,
    *,
    agent: str = "",
    approval: str = "",
    note: str = "",
) -> O.Outcome:
    """`lanes approve <name>`: a PERSON approves the lane template as it is now (B8647b69e06).

    The only writer of `approval.granted` under the subject ``lane-template:<name>``. An agent
    is refused, and told the route that exists (B0136d30f33): ``approval="request"`` files a
    request showing the template (name, digest, harness, route, budget), the operator answers
    it in chat, and the same call with ``approval=<id>`` records the approval as theirs."""
    if not name:
        return O.failed("lanes", "a template name is required: `ddflow lanes approve <name>`")
    if name.startswith((AU.GRANT_NAME, AU.REVOKE_NAME)):
        return _login_consent(name, cfg, log, agent, approval, note)
    if name.startswith((PP.GRANT_NAME, PP.REVOKE_NAME)):
        return _plugin_consent(name, cfg, log, agent, approval, note, mod=PP, what="project")
    if name.startswith((LH.GRANT_NAME, LH.REVOKE_NAME)):
        return _plugin_consent(name, cfg, log, agent, approval, note)
    templates, _notes = T.load(Path(repo) / cfg.swarm.launch_templates_file)
    t = templates.get(name)
    if t is None:
        known = ", ".join(sorted(templates)) or "none"
        return O.failed("lanes", f"no template {name!r} (templates: {known})")
    proxy = _stamp(log, cfg, lambda who: T.canon(who, t), agent, approval, note)
    if isinstance(proxy, O.Outcome):
        return proxy
    try:
        granted = T.approve(log, t, requested_agent=agent, note=note, proxy=proxy)
    except AP.ApprovalRefused as exc:  # a person's act: refused under an agent identity
        return O.refused("lanes.approve", str(exc) + PERSON)
    return O.ok(
        "lanes.approve",
        name=name,
        digest=t.digest(),
        approved_by=granted.actor.user,
        text=f"template {name!r} approved at digest {t.digest()} by {granted.actor.user}",
    )


def _login_consent(
    name: str, cfg, log, agent: str, approval: str = "", note: str = ""
) -> O.Outcome:
    """`lanes approve auth:<harness>` / `revoke-auth:<harness>`: a PERSON consents to (or
    withdraws) the harness's read-only login pass-through (AA-lane-native-auth). An agent is
    refused with the same route as a template approval; its request names the exact files."""
    revoking = name.startswith(AU.REVOKE_NAME)
    harness = name[len(AU.REVOKE_NAME if revoking else AU.GRANT_NAME) :]
    if not harness:
        prefix = AU.REVOKE_NAME if revoking else AU.GRANT_NAME
        return O.failed("lanes", f"name the harness: `ddflow lanes approve {prefix}<harness>`")
    files = AU.files_for(cfg.lanes.auth, harness)
    if not revoking and not files:  # before any request: there is nothing a person could approve
        return O.refused(
            "lanes.approve",
            f"[lanes].auth.{harness} lists no file: set it in the local layer first "
            f"(`ddflow config --set lanes.auth.{harness} ... --local`)",
        )
    proxy = _stamp(
        log,
        cfg,
        lambda who: AU.canon(who, harness, files, revoking=revoking),
        agent,
        approval,
        note,
    )
    if isinstance(proxy, O.Outcome):
        return proxy
    try:
        if revoking:
            granted = AU.revoke(log, harness, requested_agent=agent, proxy=proxy, note=note)
        else:
            granted = AU.grant(log, harness, files, requested_agent=agent, proxy=proxy, note=note)
    except AP.ApprovalRefused as exc:
        return O.refused("lanes.approve", str(exc) + PERSON)
    what = "revoked" if revoking else f"consented for {', '.join(files)}"
    return O.ok(
        "lanes.approve",
        name=name,
        digest=granted.digest,
        approved_by=granted.actor.user,
        text=f"{harness} login pass-through {what} by {granted.actor.user}",
    )


def _project_data(harness: str, cfg) -> str:
    """The rendered data of the project plugin for the consent preview; "" for a harness with no
    plugin (the canonical request then refuses it by name)."""
    h = HR.get(harness)
    if h is None or h.hooks is None or h.hooks.style != "plugin":
        return ""
    try:
        return HP.consent_data(h, cfg)
    except ValueError:  # a descriptor the plugin cannot be rendered from: no data to show
        return ""


def _plugin_consent(
    name: str, cfg, log, agent: str, approval: str = "", note: str = "", *, mod=LH, what="lane"
) -> O.Outcome:
    """Consent to (or withdraw) the exact hook plugin bytes for one harness.

    ``mod`` picks the plugin (``lanehooks``: the lane's private plugin; ``projectplugin``: the
    project plugin). CLI and MCP reach this same path through ``lanes approve``. The canonical
    request carries ``mod.consent_diff``, the authoritative preview, with file/version metadata and digest;
    ``_stamp`` validates every agent-presented approval id against that current state.
    """
    revoking = name.startswith(mod.REVOKE_NAME)
    harness = name[len(mod.REVOKE_NAME if revoking else mod.GRANT_NAME) :]
    if not harness:
        prefix = mod.REVOKE_NAME if revoking else mod.GRANT_NAME
        return O.failed("lanes", f"name the harness: `ddflow lanes approve {prefix}<harness>`")
    data = "" if revoking or mod is not PP else _project_data(harness, cfg)
    try:
        proxy = _stamp(
            log,
            cfg,
            lambda who: mod.canon(
                who, harness, revoking=revoking, **({"data": data} if data else {})
            ),
            agent,
            approval,
            note,
        )
        if isinstance(proxy, O.Outcome):
            return proxy
        if revoking:
            granted = mod.revoke(log, harness, requested_agent=agent, proxy=proxy, note=note)
        else:
            granted = mod.grant(log, harness, requested_agent=agent, proxy=proxy, note=note)
    except AP.ApprovalRefused as exc:
        return O.refused("lanes.approve", str(exc) + PERSON)
    action = "revoked" if revoking else "approved"
    preview = (
        ""
        if revoking
        else "\n\nApproved plugin diff:\n"
        + (mod.consent_diff(data) if data else mod.consent_diff())
    )
    return O.ok(
        "lanes.approve",
        name=name,
        harness=harness,
        digest=granted.digest,
        approved_by=granted.actor.user,
        text=(
            f"{harness} {what} hook plugin {action} at digest {granted.digest} by "
            f"{granted.actor.user}{preview}"
        ),
    )


def lane_rows(ledger, cfg, at: float, show_all: bool = False) -> list[dict]:
    """The lanes as an answer holds them. Every waiting lane waits on the same blocked items, so
    their rows are `[output].max_rows` in all (at least one each); `stalls_total` is the count,
    and ``show_all`` lifts the cap as it does for the lanes themselves."""
    waiting = sum(1 for ln in ledger if ln.stalls)
    cap, _locked = RO.row_cap(cfg, show_all)
    most = max(1, cap // waiting) if cap and waiting else 0
    return [ln.as_dict(at, most) for ln in ledger]


def _coordinator(data: dict, ledger, st, cfg, at: float, offer, item: str, view: str) -> O.Outcome:
    """`view=coordinator` (the full screen) or `view=lease` (its holders table alone)."""
    suites, queued = SL.running(cfg, now=at)
    cv = CV.build(ledger, st, cfg, at, offer, suites=suites, item=item)
    cv["suites_queued"] = queued
    data["coordinator"] = cv
    data["text"] = CV.render(cv) if view == "coordinator" else CV.render_holders(cv)
    if view == "lease":
        data["holders"] = cv["holders"]
    return O.ok("lanes", **data)


def _add_external(
    data: dict, repo: Path, cfg, st, at: float, table: PS.ProcTable = PS.DEFAULT
) -> bool:
    """Put the external rows in the answer and their section in its text; whether there are any.
    ``external_note`` says, with the next step, when the host cannot be scanned (a structured
    answer for a remote or container server: the local agent runs the listing itself)."""
    ext = external_rows(repo, cfg, st, at, table)
    data["external"] = [r.as_dict() for r in ext]
    data["external_note"] = ""
    if ext:
        data["text"] = "\n".join(x for x in (data["text"], EXT.render(ext)) if x)
    elif cfg.lanes.show_external and not table.available():
        data["external_note"] = EXT.UNAVAILABLE
        data["text"] = "\n".join(x for x in (data["text"], "EXTERNAL: " + EXT.UNAVAILABLE) if x)
    return bool(ext)


def external_rows(repo: Path, cfg, st, at: float, table: PS.ProcTable = PS.DEFAULT) -> list:
    """User-run sessions of known harnesses (HYB-co-visibility): read-only, found in the
    ``table`` snapshot, with the item of the live lease whose worktree holds their directory.
    Off with ``[lanes] show_external = false``; live ddflow lanes (registered pids) are never
    listed."""
    if not cfg.lanes.show_external or not table.available():
        return []
    names = {
        h: tuple(d.detect.process_names)
        for h in HR.ids()
        if (d := HR.get(h)) is not None and getattr(d, "detect", None) is not None
    }
    lane_pids = [
        pid
        for e in LREG.all_entries(repo)
        if LREG.live(e, at)  # an ended entry's pid may belong to anyone now
        for pid in (e.lane_pid, e.supervisor_pid)
        if pid > 0
    ]
    rows = EXT.scan(
        names,
        table.snapshot(),
        own_pid=PROC.current_pid(),
        own_uid=table.own_uid(),
        skip_pids=lane_pids,
        runners=tuple(cfg.lanes.external_runners),
        limit=int(cfg.lanes.external_max_rows),
    )
    leases = [
        (iid, str(W.load_path(repo, lz.worktree)), lz.holder)
        for iid, lz in st.active_leases(at, cfg.lease.grace_s).items()
        if lz.worktree
    ]
    return EXT.attach_items(rows, leases)


def _ended(data: dict, events, cfg) -> O.Outcome:
    """``view=ended``: the ``lane.ended`` records, newest first."""
    data["ended"] = EN.rows(events, int(cfg.lanes.fleet_max_rows))
    data["text"] = LN.render_ended(data["ended"])
    if not data["ended"]:
        return O.nothing("lanes", "no lane run has ended on record", **data)
    return O.ok("lanes", **data)


def _advise(data: dict, ledger, limit, ctx) -> O.Outcome:
    """``view=advise``: the moves, with the wait-cycle moves folded in."""
    log, st, cfg, events, at = ctx
    cap = cfg.lanes.advise_max
    cycles, alarms = wait_report(log, st, cfg, events, at)
    moves = wait_moves(LN.advise(ledger, limit, max_moves=cap), cycles, alarms, cap)
    data["moves"] = [m.as_dict() for m in moves]
    data["text"] = LN.render_advice(moves)
    data["limit"] = {"limit": limit.limit, "mode": limit.mode, "reason": limit.reason}
    if not moves:
        return O.nothing("lanes", "no lane needs a move", **data)
    return O.ok("lanes", **data)


def _brief(data: dict, ledger, lane: str, ctx, repo: Path) -> O.Outcome:
    """``view=brief``: that lane's whole first prompt."""
    events, st, cfg, at, offer = ctx
    found = LN.find(ledger, lane) if lane else None
    if found is None and lane:  # `lanes resume` offers this for an agent past the window
        found = LN.find(
            FR.ledger(events, st, cfg, at, offer, probe=running.running_since(repo)), lane
        )
    if found is None:
        names = ", ".join(LN.safe(ln.name) for ln in ledger) or "none active"
        return O.failed(
            "lanes", f"no lane {LN.safe(lane)!r} (or not one): lanes are {names}", **data
        )
    brief = LN.lane_brief(found, st, cfg, ledger) + brief_section(repo, cfg, events, found.name)
    return O.ok("lanes", **{**data, "lane": found.name, "brief": brief})


#: The default of ``lanes(directive=...)``: nothing to record.
_NO_DIRECTIVE: Mapping[str, str] = MappingProxyType({})


def _unfolded(
    repo: Path,
    view: str,
    lane: str,
    agent: str,
    directive: Mapping[str, str],
    pty: Mapping[str, object],
) -> O.Outcome | None:
    """The views that answer without folding the log (a record, or a supervisor's own socket)."""
    if view == "directive":
        return lane_directive(repo, lane, agent=agent, **directive)
    if view == "pty":
        return lanes_pty(repo, lane, pty, agent=agent)
    return None


def lanes(  # noqa: PLR0913 - one keyword per view's own arguments (directive, iolog, pty, park)
    repo: Path,
    *,
    view: str = "state",
    lane: str = "",
    now: float | None = None,
    agent: str = "",
    show_all: bool = False,
    directive: Mapping[str, str] = _NO_DIRECTIVE,
    iolog: Mapping[str, object] = NO_ARGS,
    pty: Mapping[str, object] = NO_ARGS,
    reason: str = "",
    restore: str = "",
    approval: str = "",
) -> O.Outcome:
    """The ledger (``state``), one lane's first prompt (``brief``) or the moves (``advise``).

    ``show_all`` lists the ghost lanes too and lifts the row cap (the ledger views only).
    ``directive`` (view ``directive``, the one write besides ``approve``): text, text_file,
    item, agent_id and brief of the launch directive to record for ``lane``. ``iolog`` (view ``log``):
    tail, since, kind, grep, max_tokens and check of the lane's io log read (RS-lane-io-log).
    ``approval`` (view ``approve``, an agent): ``request`` files the operator's approval request,
    then the id they answered; ``reason`` is recorded with it.
    ``reason`` and ``restore`` (views ``park``, ``discard``): why, and what restores a parked lane
    (DX-park-record). ``pty`` (view ``pty``): cmd, text, kind, attach, tail, max_tokens of the lane's
    pty supervisor (RS-pty-supervisor); it needs no folded log, so it answers before the load."""
    view = view or "state"
    if view not in VIEWS:
        return O.failed("lanes", f"unknown view {view!r}: one of {', '.join(VIEWS)}")
    early = _unfolded(Path(repo), view, lane, agent, directive, pty)
    if early is not None:
        return early
    log, cfg, st = _load(repo, agent)
    if view == "approve":
        return lane_template_approve(
            Path(repo), lane, cfg, log, st, agent=agent, approval=approval, note=reason
        )
    if view == "log":
        return lanes_log(Path(repo), lane, cfg, log.read_all(), iolog)
    at = time.time() if now is None else now
    events = log.read_all()
    limit = limit_now(Path(repo), log, cfg, st)
    offer = plan_for(Path(repo), log, cfg, st, purpose="view", agent=NOBODY, now=at)
    probe = running.running_since(Path(repo))
    ledger = LN.build(events, st, cfg, at, offer, probe=probe)
    ledger = WK.flag(ledger, st, cfg, at, WK.gather(Path(repo), cfg, at), probe)
    held = st.active_leases(at, cfg.lease.grace_s)
    ledger = LBL.mark(ledger, LBL.shown(Path(repo), st, cfg, at), at, held)
    # Every field of the wire shape is always set, so a "nothing" answer is the same body
    # on both surfaces (no null-padded lead).
    data: dict = {
        "view": view,
        "now": at,
        "lanes": lane_rows(ledger, cfg, at, show_all),
        "external": [],
        "external_note": "",
        "gone": 0,
        "more": 0,
        "lane": "",
        "brief": "",
        "moves": [],
        "limit": {},
        "text": "",
        "fleet": [],
        "fleet_total": 0,
        "resume": {},
        "coordinator": {},
        "ended": [],
        "owners": {},
        "owner": {},
        "log": {},
        "parked": [],
        "controller": None,
        "controllers": [],
        "handle": None,
        "chain": None,
        "cursor": None,
        "next_item": None,
        "foreign_ids": None,
    }
    parked = park_outcome(
        Path(repo), view, lane, (reason, restore), data, (log, cfg, st, at, agent)
    )
    if parked is not None:
        return parked
    if view in ("coordinator", "lease"):
        return _coordinator(data, ledger, st, cfg, at, offer, lane, view)
    if view == "resume" and not lane:  # RS-session-start-resume: no lane = the RESUME LANES plan
        return resume_plan(Path(repo), data, log, cfg, st, offer)
    if view in ("fleet", "resume"):
        return fleet_view(
            data,
            view=view,
            lane=lane,
            events=events,
            st=st,
            cfg=cfg,
            now=at,
            plan=offer,
            probe=running.running_since(Path(repo)),
        )
    if view == "ended":
        return _ended(data, events, cfg)
    if view == "brief":
        return _brief(data, ledger, lane, (events, st, cfg, at, offer), Path(repo))
    if view == "advise":
        return _advise(data, ledger, limit, (log, st, cfg, events, at))
    roster = LN.select_roster(ledger, cfg, show_all=show_all)
    data["lanes"] = lane_rows(roster.shown, cfg, at, show_all)
    if view == "lead":
        lead = _lead_outcome(ledger, roster, st, at, agent, cfg, Path(repo), data)
        lead.data["not_visible"] = NOT_VISIBLE
        lead.data["text"] += f"\n{NOT_VISIBLE}"
        return lead
    data.update(roster.counts())
    data["text"] = LN.render_ledger(roster.shown, at, roster.footer)
    data["not_visible"] = NOT_VISIBLE
    data["text"] += f"\n{NOT_VISIBLE}" + HL.text_suffix(Path(repo), cfg)
    has_external = _add_external(data, Path(repo), cfg, st, at)
    if not roster.shown:  # exit 2 is about lanes; the external sessions ride along in the data
        more = f"; {len(data['external'])} user-run session(s) listed as external" * has_external
        return O.nothing("lanes", f"no lanes active in the window{more}", **data)
    return O.ok("lanes", **data)


def lanes_watch(draw, mark, *, interval_s: float) -> int:
    """Redraw the ledger when the log changes or every ``interval_s``, until interrupted.

    The CLI's `--watch`: a foreground loop over the cheap "did the log grow" question; it
    starts no thread and no daemon and spawns nothing.
    """
    return _watch(draw, mark, interval_s=interval_s)
