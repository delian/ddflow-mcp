"""Health checks: `ddflow doctor` and every finding it assembles, and `ddflow recover`."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...config import Config
from ...config_sections.agent import router_coverage_notes
from ...core import graph_needs as GN
from ...core import outcome as O
from ...core import progress as PR
from ...core.schedule import is_external, unpickable
from ...core.stuck import stuck_edges
from ...core.tier import unknown_tier_notes
from ...infra import container as CT
from ...infra import worktree as W
from ...infra.store import Store
from ...services import adopt as AD
from ...services import cachettl as CTL
from ...services import claudehooks as CH
from ...services import cleanup as CL
from ...services import configcompat as CC
from ...services import doctor_host as DH
from ...services import embed as EMB
from ...services import eventcommit as EC
from ...services import external as EX
from ...services import file_size as FSZ
from ...services import flakes as FK
from ...services import flowstate as FL
from ...services import gateenv as GENV
from ...services import harness_suspend as HSUS
from ...services import hook_matcher as HM
from ...services import hostline as HL
from ...services import lanerelease as LR
from ...services import lanerotate as LROT
from ...services import launchers as LA
from ...services import leasebreak as LBR
from ...services import leases as L
from ...services import logblobs as LB
from ...services import mergedrivers as MD
from ...services import pins_merge as PM
from ...services import rates as RT
from ...services import repairs as RP
from ...services import repo_hygiene as RH
from ...services import schedule_doctor as SDOC
from ...services import sessions as SS
from ...services import shardmarks as SM
from ...services import shared_files as SF
from ...services import startcost as SC
from ...services import upgrade as UP
from ...services import upgrade_check as UC
from ...services import upgrade_start as US
from ...services import workflow as WF
from ...services.approvals import audit as AUD
from ...services.approvals import overrides as OVR
from ...services.approvals._harness_scan import one_read
from ...services.completion import verdict
from ...services.export import select as export_select
from ...services.gates import load_gates
from ...services.guidance import ruleview as RULEVIEW
from ...services.lanes import auth as LAUTH
from ...services.lanes import owner as LOWNER
from ...services.review import degraded_notes, load_reviewers
from ...views import human
from ...views.markdown import render_views, stale_views
from .. import items as _items
from .._base import _load
from ..lifecycle.planning import plan_for
from ..refs import stale_references
from .foldnotes import FOLD_PROBLEMS_SHOWN, fold_problem_notes  # noqa: F401  (re-exported)
from .health_notes import _dupe_note, _export_target_notes, _rules_findings, _untitled
from .mcpfresh import _doctor_notes as _mcp_server_notes
from .records import _contest_problems
from .recovery_notes import _recovery_findings
from .waitcycles import wait_findings, wait_order, wait_report, wait_rows

_stale_glob_notes = LBR.stale_glob_notes  # B56dc2baaf6 pin; moved, keep the name here


def _stale_glob_section(
    repo: Path, cfg, st, agent: str, fix: bool, problems: list[str], notes: list[str]
) -> None:
    """The stale-package-glob part of `doctor`, appended onto ``problems``/``notes``: the
    notes, or -- the `--fix-stale-globs` flag -- each item's stale glob rewritten to its
    package path and each live lease retargeted (B-stale-globs-after-split-wave). A stale
    glob the fix could not rewrite is a PROBLEM: the caller asked for a rewrite and it did
    not happen."""
    if fix:
        p, n = _apply_stale_globs(repo, cfg, st, agent)
    else:
        p, n = [], _stale_glob_notes(repo, st)
    problems += p
    notes += n


def _apply_stale_globs(repo: Path, cfg, st, agent: str) -> tuple[list[str], list[str]]:
    """`ddflow doctor --fix-stale-globs`: rewrite the stale package glob of every unfinished
    item to its package path, so no open item is left leasing a module that no longer is,
    and each holder's lease is retargeted to the package (B-stale-globs-after-split-wave).
    Returns `(problems, notes)`: a rewrite `items.update` refused is a problem; a correction
    parts held back against another live lease is a problem that says so."""
    if not LBR.has_py_glob(st):
        return [], []  # no `x.py` glob can name a package: do not touch git for nothing
    tracked = LBR._tree_files(repo)
    if tracked is None:
        return ["stale task globs not fixed: git could not list the tracked files"], []
    problems: list[str] = []
    notes: list[str] = []
    for item_id, stale in LBR.stale_glob_updates(st, tracked):
        corrected = [dict(stale).get(g, g) for g in st.items[item_id].globs]
        out = _items.update(repo, item_id, _items.ItemEdit(globs=corrected), agent=agent)
        if out.exit != O.OK:
            problems.append(f"{item_id}: stale globs not corrected: {out.reason or out.exit}")
            continue
        withheld = out.data.get("globs_withheld") or []
        if withheld:
            problems.append(f"{item_id}: globs partly corrected; withheld: {', '.join(withheld)}")
        else:
            notes.append(f"{item_id}: globs corrected to {', '.join(corrected)}")
    return problems, notes


def _dependency_findings(repo: Path, cfg, st, problems: list[str], notes: list[str]) -> None:
    """Dependencies that can never be met, and external ones not yet observed."""

    configured = EX.repos(cfg, repo)
    for iid, dep, cmd in stuck_edges(st):
        how = "removed" if st.items[dep].removed else "abandoned"
        problems.append(
            f"{iid} needs {dep!r}, which is {how} and will never be done, so {iid} is "
            f"stuck for good: `{cmd}`"
        )
    # Live items only, as `external.referenced` observes: a removed item's dependency
    # produced a finding `external sync` would never clear (roborev 829).
    for it in (i for i in st.items.values() if not i.removed):
        problems += [
            f"{it.id} needs unknown item {dep!r}"
            for dep in it.needs
            if dep not in st.items and not is_external(dep)
        ]
        for dep in (d for d in it.needs if is_external(d)):
            name = dep.partition(":")[0]
            if name not in configured:
                problems.append(
                    f"{it.id} needs {dep!r}, but {name!r} is not in [schedule] repos -- it "
                    f"can never be observed, so {it.id} can never start"
                )
            elif dep not in st.external:
                notes.append(f"{it.id} needs {dep!r}, not yet observed: `ddflow external sync`")


def _finished_phase_remedy(detail: str, st, cfg: Config, item: str, repo: Path) -> str:
    """B5189cc5756: offer `ddflow complete` only when it would succeed.

    `unpickable()` (core) states the fact and the default remedy; whether completion is
    allowed is decided in exactly one place, `completion.verdict()`, so it is asked here
    rather than re-derived. `model=""` is harmless: the reviewer-independence blocker is
    applied to tasks only, never to a phase, so an unknown author model cannot put a
    spurious blocker into this remedy.
    """

    v = verdict(st, cfg, item, repo=repo)
    if v.may_complete:
        return detail
    fact = detail.split(" — ", 1)[0]
    # Quoted whole, not cut at a first ". ": that split is not sentence-aware, and a gate
    # named `review. final` came out as `review`, a gate that does not exist.
    why = " ".join(b.strip() for b in v.blockers)
    return (
        f"{fact} — `ddflow complete {item}` would refuse: {why} See "
        f"`ddflow gate status {item}`, or file the work that remains"
    )


def _primary_mid_merge(repo: Path, problems: list[str], notes: list[str]) -> None:
    """B6926ec1ad9: a merge left half-done in the primary fails every later `merge`, by
    every agent, and agents may not touch the primary to clear it."""

    mid = W.merging(repo)
    if mid is None:
        notes.append(f"git could not list unmerged paths in {repo}: mid-merge state unknown")
        return
    if not mid:
        return
    in_merge = W.git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    problems.append(
        f"the primary checkout {repo} is mid-merge "
        + (
            "(MERGE_HEAD set): every `ddflow merge` will fail until it is concluded "
            f"or aborted. If nobody is resolving it by hand, `git -C {repo} merge --abort`."
            if in_merge
            else "(unmerged paths, no MERGE_HEAD: a squash, cherry-pick or rebase left "
            f"half-done): every `ddflow merge` will fail. `git -C {repo} status` names the "
            f"operation and its --abort; a squash is cleared with `git -C {repo} reset "
            "--merge`."
        )
    )


#: How many new shard names the doctor note lists before it counts the rest.
_SHARDS_SHOWN = 8


def _unknown_author_notes(repo: Path, log, ctx: RP.Context | None = None) -> list[str]:
    """ONE note naming event shards whose agent id has no committed history.

    A pull request can add `.ddflow/events/<anybody>.jsonl`: the log is merged by union
    with content-addressed ids and no signatures, so a new author's first records arrive
    with the standing of everyone else's (`core/provenance.py` marks what they say; this
    says that a stranger said it). "Seen before" is the base branch's committed tree --
    this agent's own shard is never new to itself -- and a shard the operator reviewed
    (data repair `unknown-author-shards`) is not named again. Git unable to say is
    `unavailable`, never silence: a repository where the check could not run must not
    read as clean.
    """
    ctx = ctx or RP.context(repo, log, Config.load(repo))
    try:
        new, base = RP.unknown_authors(ctx)
    except RP.Unavailable as exc:
        return [
            f"unavailable: event-shard authorship was not checked ({exc}) -- git could not "
            "say which agent ids are new, so none are reported as known"
        ]
    if not new:
        return []
    names = ", ".join(n.removesuffix(".jsonl") for n in new[:_SHARDS_SHOWN])
    names += " ..." if len(new) > _SHARDS_SHOWN else ""
    return [
        f"{len(new)} event shard(s) written by an agent id with no committed history on "
        f"{base}: {names} -- a pull request can add one. Check who wrote it "
        "(`git log -- .ddflow/events/<id>.jsonl`) before trusting its decisions and lessons"
    ]


def _driver_drift_notes(repo: Path) -> list[str]:
    """One note naming driver docs that differ from the templates this ddflow ships, each
    with WHAT the difference is (the Managed state): an unedited older release, a hand edit,
    a newer ddflow's format, or a copy with no stamp."""
    lagging = AD.driver_states(repo)
    if not lagging:
        return []
    why = {
        AD.DOC_STALE: "older release",
        AD.DOC_EDITED: "edited by hand",
        AD.DOC_NEWER: "newer format: upgrade ddflow",
        AD.DOC_LEGACY: "no version stamp",
    }
    names = ", ".join(f"{rel} ({why.get(st, st)})" for rel, st in lagging.items())
    note = f"driver docs differ from the templates this ddflow ships: {names}"
    if all(st == AD.DOC_NEWER for st in lagging.values()):
        return [note + " — a refresh will not overwrite them; upgrade ddflow"]
    return [
        note + " — `ddflow adopt --refresh-docs` rewrites them (and the rules blocks) and"
        " nothing else"
        + ("; upgrade ddflow for the newer ones" if AD.DOC_NEWER in lagging.values() else "")
    ]


def _orphan_notes(events: list) -> list[str]:

    lost = len(SS.unadopted_orphans(events))
    if lost <= 0:
        return []
    return [
        f"{lost} prompt/note event(s) have no session id — "
        "`ddflow session adopt-orphans` attaches them to the nearest session"
    ]


def _launcher_findings(
    repo: Path, problems: list[str], notes: list[str], policy: str = "warn"
) -> None:
    """A launcher recorded in a hook or MCP entry whose target is gone. The git hooks fail
    open now, so the check silently stops: a PROBLEM, unless `ddflow` on PATH still runs
    it (B-dangling-precommit-hook)."""

    for d in [*LA.findings(repo), *LA.fresh_clone(repo, policy)]:
        (notes if d.fallback else problems).append(d.render())


#: How many uncommitted shards doctor names before it summarises.
_SHARDS_NAMED = 3


def _loose_shards(repo: Path) -> list[str]:
    """Event shards git has not committed: a clone or a pull gets an incomplete log
    (Bcd3512c891). Each shard is named by OWNER and AGE (DX-agent-end-commit): the agent
    whose shard it is, and how long it has sat uncommitted. A loose blob carries no owner of
    its own, so its path names it, as before."""

    shards = EC.uncommitted_shards_named(repo)
    if shards is None:
        return ["could not tell whether the event shards are committed: git status failed"]
    blobs = EC.uncommitted_blobs(repo)
    if not shards and not blobs:
        return []
    names = [
        n["owner"] if n["age_s"] is None else f"{n['owner']} ({n['age_s']}s)" for n in shards
    ] + list(blobs)
    total = len(shards) + len(blobs)
    text = ", ".join(names[:_SHARDS_NAMED]) + (", ..." if total > _SHARDS_NAMED else "")
    stage = ".ddflow/events" + (" .ddflow/blobs" if blobs else "")
    return [
        f"{total} event shard(s) not committed ({text}): a clone or a pull gets an "
        f"incomplete log; `git add {stage} && git commit -m 'events' -- {stage}`"
    ]


@contextmanager
def _check(timings: list[tuple[str, float]], name: str) -> Iterator[None]:
    """Time one named doctor check, appending ``(name, elapsed_seconds)`` to `timings`.

    FOC-doctor-slow: doctor ran over 14 minutes on a 116 MB log with nothing saying
    WHERE. Timing every check makes the slow one a named row instead of a silent wait,
    and an over-budget row is reported as a note below.
    """
    started = CLOCK.monotonic()
    try:
        yield
    finally:
        timings.append((name, CLOCK.monotonic() - started))


def _over_budget_notes(
    timings: list[tuple[str, float]], budget: float
) -> tuple[dict[str, float], list[str]]:
    """A note per check that exceeded its budget (FOC-doctor-slow); the timing table always."""
    table = {name: round(secs, 2) for name, secs in timings}
    if budget <= 0:
        return table, []
    return table, [
        f"doctor check {name} took {secs:.1f}s — over the {budget:g}s per-check budget"
        for name, secs in timings
        if secs > budget
    ]


def _finished_ids(st) -> list[str]:
    """Ids of items that are done or abandoned: their heartbeat loops are noise."""
    return [i for i, it in st.items.items() if it.terminal]


def doctor(  # noqa: PLR0915 -- the doctor registry grows one statement per findings source
    repo: Path,
    *,
    agent: str = "",
    parser: Any = None,
    tools: Any = None,
    accept_lost_events: bool = False,
    accept_history: bool = False,
    fix_stale_globs: bool = False,
    history: tuple[str, str, str, str] = ("", "", "", ""),
    start_texts: Any = None,
) -> O.Outcome:
    """Everything that is wrong, and everything worth knowing. Exit 1 on any problem.

    Gathers from six sources — the log's own integrity, the dependency graph, the
    workflow's coherence, container reachability, the loop detector and the lease sweep —
    and splits each finding into a PROBLEM (something is broken) or a NOTE (something you
    should know). The split is the whole value: a report where a stale index reads the
    same as a dependency cycle is a report nobody acts on.

    The body is PROSE on both surfaces (problems with advice attached), rendered by `views/human.py`.
    """
    timings: list[tuple[str, float]] = []
    with _check(timings, "load"):
        log, cfg, st = _load(repo, agent)
    # `--accept-lost-events` is the operator's explicit word that a shard's loss is known
    # (Ba24a8d32ee): the marks take the present counts. Nothing in the log is touched.
    accepted = SM.accept(repo, log) if accept_lost_events else []
    # One read of the whole log serves the data repairs and every pass below (the warm
    # parse cache makes it a digest rather than a re-parse, see infra/log.py), and saves
    # the gate-rate pass from folding again.
    with _check(timings, "repairs.context"):
        repair_ctx = RP.context(repo, log, cfg)
    if accept_history:  # recorded as `repair.applied`; the report below reads it back
        reason, note, only, approval = history  # (reason, note, only ids, approval)
        why, stamp = RP.accepted.gate(repair_ctx, agent, reason, only, approval)
        if why:
            return O.refused("doctor", why, text=why)
        keys = stamp.get("keys")
        repair_ctx = RP.accepted.accepting(
            repair_ctx,
            reason,
            note,
            only,
            approved=frozenset(keys) if keys is not None else None,
            by=stamp.get("approved_by", ""),
        )
        st = repair_ctx.st
    events = repair_ctx.events
    store = Store(repo, cfg)
    cost = SC.report(repo, cfg, agent, start_texts)  # first: it refreshes the index (stale check)
    # The log's integrity, less what a data repair has quarantined (services.repairs).
    problems, notes = RP.integrity(repair_ctx)
    # A PROBLEM (B36aa4c8ee5): a shard with two Lamport runs had two writers sharing an
    # agent id, and a lease claimed under it is "mine" in both clones. Claims record
    # their clone, so a double claim is also a CONTESTED item below.
    # (a person's `--accept-history` turns a known one into a note: services/repairs/accepted)
    clock_problems, clock_notes = RP.accepted.clock_findings(repair_ctx)
    problems += clock_problems
    notes += clock_notes
    # A PROBLEM (Ba24a8d32ee): a shard holding fewer events than this clone last saw lost them
    # to a force-push, revert, reset or deletion. Never repaired here.
    problems += [g.render() for g in SM.lost(repo, log)]
    notes += [f"{g.shard}: accepted the new count ({g.now}, was {g.was})" for g in accepted]
    notes.extend(unknown_tier_notes(st.items.values()))
    notes.extend(_orphan_notes(events))
    notes.extend(LOWNER.unowned_notes(events, st, cfg))
    notes += [*export_select.doctor_notes(repo, cfg, st), *_export_target_notes(repo, cfg)]
    notes.extend(RULEVIEW.notes(repo, cfg, st))
    with one_read():  # one read of the transcript stores serves both (bug B64e4ac13f4)
        notes.extend(
            OVR.notes(events, st, cfg)
        )  # forced completions, skips, typed-chat T3 uses ...
        notes.extend(
            AUD.findings(st, cfg)
        )  # an approved answer without proof, an expiring approval
    with _check(timings, "embed"):
        notes.extend(EMB.doctor_notes(cfg))  # the [rag] extra: present or not, never silent

    # A NOTE: a host signal this platform cannot supply only narrows what adaptive
    # parallelism steers by; it is never a failure.
    notes.extend(HL.doctor_notes(repo, cfg))
    # The effective Claude Code subagent cache TTL, and the warning while it is 5m
    # (TE-subagent-ttl): a host that launches Claude Code with the 1-hour knob already set is
    # not warned; a host on the 5-minute default is told the one-line remedy.
    notes.extend(CTL.doctor_notes(repo, cfg))
    # The lane-rotation hint (TE-context-caps): when an agent's context passes
    # [session].agent_rotate_tokens, and the auto-compact window alternative when the
    # operator chose it. Silent while the context is unmeasured (B-gap-spend is the feed).
    notes.extend(LROT.doctor_notes(cfg))
    notes.extend(
        LAUTH.doctor_notes(cfg.lanes.auth, st)
    )  # every lane login pass-through, consented or not

    # The ring the adaptive limit is folded from: unwritable or not git-ignored (notes).
    notes += [*FL.doctor_notes(repo), *FL.history_notes(cfg, events)]  # history: too little yet
    notes.extend(FK.doctor_notes(repo))  # a test that keeps failing and then passing
    notes.extend(GENV.doctor_notes(st, cfg))  # secret-shaped variables a gate ran with (warn)
    if not (repo / ".ddflow").exists():
        problems.append("no .ddflow directory — run `ddflow init`")
    _primary_mid_merge(repo, problems, notes)
    notes.extend(FSZ.doctor_notes(repo, cfg.quality.max_file_bytes))  # r-small-files
    notes.extend(
        [*RH.doctor_notes(repo), *RH.host_notes(_finished_ids(st))]
    )  # identity, core.bare, orphan suites
    notes.extend(DH.doctor_notes(repo, cfg))  # linger, user manager, unit restart policy, reboot
    if store.stale(log):
        notes.append("index is stale; it rebuilds automatically on next read")
    notes += _loose_shards(repo)
    # A blob the log names that is missing or altered is evidence that cannot be shown.
    problems.extend(f"evidence blob: {m}" for m in LB.problems(repo, events))
    # Loaded past, not refused (config._apply) -- so this is where a typo still surfaces.
    # A KNOWN knob with a value this code does not know is an INVALID VALUE, not an
    # unknown key (Bf3566bbacd) -- asked of the config's bookkeeping, never of the entry's
    # text, which holds the user's own spelling (roborev on 183bcf03 and eb6a482d).
    CC.report(repo, cfg, problems, notes)
    notes.extend(router_coverage_notes(cfg.agent.routers))
    # Events this code has no handler for: the fold skipped them (B168), so every number
    # below is computed WITHOUT them. A note, as an unknown config knob is named but the
    # old code keeps working -- the remedy is the same: bring in the newer ddflow.
    if st.skipped_kinds:
        notes.append(UP.skipped_kinds_advice(st))

    notes.extend(GN.doctor_notes(st))  # lifted phase needs; phases not yet given a needs_apply
    notes.extend(UP.doctor_notes(st))
    notes.extend(LR.warning(repo, cfg, st).splitlines())  # released entries with no integrator
    notes.extend(US.doctor_notes(repo, st))  # a start check that never reached an answer
    if release := UC.proposal(repo, cfg):  # a newer ddflow release (D-self-upgrade 2)
        notes.append(release)
    notes.extend(fold_problem_notes(st))

    with _check(timings, "plan"):
        p = plan_for(repo, log, cfg, st, purpose="structure", agent=log.agent_id)
    problems += ["dependency cycle: " + " -> ".join(cyc) for cyc in p.cycles]
    problems += _contest_problems(st)

    # B19: work that EXISTS and that `next` can never offer. Every other check here
    # measures the items that are present; this one asks whether any of them can be picked
    # up, which is the question that went unasked while 37 filed follow-ups sat invisible
    # on the source project with every audit exiting 0.
    for u in unpickable(st, cfg):
        if u.kind == "finished_phase":
            u.detail = _finished_phase_remedy(u.detail, st, cfg, u.item, repo)
        (problems if u.severity == "problem" else notes).append(u.render())

    # B24/B25: does ddflow's own machinery fire? Both are NOTES, not problems — a flaky
    # gate and a stalled cadence are facts about the tooling, and failing `doctor` on them
    # would block work on a defect in the thing that checks the work.
    notes += [f"gate {f.gate} {f.detail}" for f in RT.failing_gates(RT.gate_rates(events), cfg)]
    notes += [f"cadence behind schedule: {r.render()}" for r in RT.stalled(st, cfg)]
    _dependency_findings(repo, cfg, st, problems, notes)
    _stale_glob_section(repo, cfg, st, agent, fix_stale_globs, problems, notes)
    # Shared files (D-shared-globs): an append-only glob git does not union-merge, and a
    # shared generated file with no merge strategy at all.
    # the rendered views tell a quoted conflict block from a conflict (B-viewmarkers)
    fresh_views = render_views(st, cfg)
    shared_problems, shared_notes = SF.findings(repo, cfg, fresh_views)
    problems += shared_problems
    notes += shared_notes
    # A generated view that fell behind the log (DOC-queue-render-stamp): a note with its stamp.
    notes += stale_views(repo, cfg, fresh_views)
    # The workflow's own coherence. A pipeline naming a gate that has no definition is the
    # one config error that is both silent and permanent -- every item entering the
    # pipeline blocks on an outcome that can never be recorded -- so it belongs in the
    # command an operator runs when something is wrong, not only in `ddflow workflow`.
    for f in WF.check(cfg, load_gates(repo, cfg), repo):
        # `f.subject: f.detail`, not `f.render()` -- doctor prefixes its own severity, and
        # "PROBLEM: [problem] ..." reads like a bug in the tool reporting the bug.
        (problems if f.level == WF.PROBLEM else notes).append(f"{f.subject}: {f.detail}")

    # The reviewer endpoints are fetched HERE and handed down: `infra.container` must not
    # reach up into `services.review` to get them.
    try:
        urls = [(r.name, r.base_url) for r in load_reviewers(repo) if r.enabled]
    except Exception:
        urls = []
    notes.extend(CT.warnings(repo, cfg, urls))
    # Reviewers a quota/exhaustion wall marked degraded and shed (B8efd3d1bc4): surfaced
    # here rather than as a run of silently `unavailable` rubber_duck/critic gates. Only a
    # mark still within [review].degraded_cooldown_s is still a shed (bug B066719c493).
    notes.extend(degraded_notes(st, cfg.review.degraded_cooldown_s))

    # The rules surface. MISSING is a PROBLEM: an agent with no project rules does not know
    # it must claim before editing, and every coordination guarantee here rests on that. A
    # drifted or stripped block is a note — the agent has rules, they are just not current.
    _rules_findings(repo, st.highest_version, problems, notes)

    _launcher_findings(repo, problems, notes, cfg.enforce.commit_without_lease)
    notes.extend(_mcp_server_notes(repo))  # a stale or legacy MCP server (B183a60f80a)
    found, extra = stale_references(repo, parser, tools)
    problems += found
    notes += extra
    notes += (
        _driver_drift_notes(repo)
        + PM.driver_notes(repo, cfg)
        + MD.duplicate_merge_attributes(repo)
        + PM.hook_notes(repo, cfg)
    )
    notes += CH.hook_drift_lines(
        repo, set(AD.adopted_agents(repo))
    )  # stale or missing harness hooks
    notes += [f"hooks: {line}" for h in CH.HOOKS if (line := HM.lag(repo, h))]
    notes += AD.adopt_notes(repo, cfg)
    notes += HSUS.doctor_notes(repo, cfg)  # a config an earlier adopt wrote for a suspended agent
    notes += _unknown_author_notes(repo, log, repair_ctx)
    notes += RP.doctor_notes(repair_ctx, skip=RP.DOCTOR_WORDED)

    with _check(timings, "progress"):
        for f in PR.detect(log.read_all(), st, cfg):
            (problems if f.severity == "block" else notes).append(f.render())
    found, held = _recovery_findings(L.scan(log, cfg, repo))
    problems += found
    notes += held

    # B71dedb76d2: a removed item whose holder's branch is here and whose lease is live.
    problems += [
        x.render()
        for x in CL.stranded_leases(W.repo_root(repo), cfg, st, log.clone_id(create=False))
    ]
    for path in CL.unclaimed_trees(repo, cfg, st):
        notes.append(f"worktree {path} exists but no item claims it")
    notes += _untitled(st)
    notes += _dupe_note(st, cfg)
    problems += wait_findings(
        (waits := wait_report(log, st, cfg, events)).cycles, cfg, waits.alarms
    )
    ordered = wait_order(log, st, cfg, waits.cycles, notes, repo)
    notes += LBR.doctor_notes(st, cfg, events, log.root)  # yield-requested/breakable leases
    notes += cost.notes()
    sched_problems, sched_notes = SDOC.doctor_findings(repo, cfg, st, CLOCK.wall())  # SJ-doctor
    problems += sched_problems
    notes += sched_notes
    table, over = _over_budget_notes(timings, cfg.health.check_budget_s)
    notes += over
    data: dict[str, Any] = {
        "problems": problems,
        "notes": notes,
        "check_timings": table,
        "over_budget": over,
        "events": st.event_count,
        "items": len(st.items),
        "agent": log.agent_id,
        "repo": str(repo),
        "index_stale": store.stale(log),
        "fts": bool(store.fts),
        "wait_cycles": [],
        "wait_alarms": [],
        **wait_rows(*waits),
        "auto_order": ordered,
        **cost.data(),
    }
    out = (
        O.failed("doctor", f"{len(problems)} problem(s)", **data)
        if problems
        else O.ok("doctor", **data)
    )
    out.data["text"] = human.render(out)
    return out
