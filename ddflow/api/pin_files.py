"""`pins regenerate`: the application-layer entry (DX-pins-regenerate)."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..adapters import git as G
from ..config import Config
from ..core import outcome as O
from ..core.events import SkewRefused
from ..infra import worktree as W
from ..infra.fsio import LockTimeout
from ..services import approval as AP
from ..services import drift as DR
from ..services import install_info as I
from ..services import leasekeep as LK
from ..services import mergedrivers as MD
from ..services import pins as PN
from ..services import pins_evidence as PE
from ..services import pins_merge as PM
from ..services import pins_refresh_main as PRM
from ..services import pins_written as PW
from ..services.approvals import class_states as APCS
from ..services.approvals import consume as CN
from ..services.approvals import policy as PO
from ..services.approvals.canon import Canon
from . import pin_all as PA
from ._base import _load
from .guard_launch import would_run as _would_run


def pins_document(a) -> str:
    """The `pins` verb a call names: its ``document`` word, or `regenerate` when only the
    regeneration's own options (``--only``/``--all``/``--check``-with-``--only``) are given
    (B46ec2dd418: `pins --only NAME` was a bare usage error)."""
    doc = (a.get("document") if hasattr(a, "get") else getattr(a, "document", "")) or ""
    only = (a.get("only") if hasattr(a, "get") else getattr(a, "only", "")) or ""
    every = (a.get("all") if hasattr(a, "get") else getattr(a, "all", False)) or False
    return doc or ("regenerate" if only or every else "")


def pins_no_document() -> O.Outcome:
    """The refusal for `pins` with neither a document nor a regeneration option: one text for
    the command line and the MCP tool."""
    return O.failed(
        "pins",
        "name an instruction file (which text of it a test pins), or `regenerate` "
        "(re-record stale pin files; `--only NAME` alone also means it)",
    )


def pins_regenerate(  # noqa: PLR0913 -- one keyword per regeneration facet; the door's flags
    repo: Path,
    *,
    only: str = "",
    check: bool = False,
    install: bool = False,
    after_merge: bool = False,
    verb: str = "regenerate",
    target: str = "",
    start: Path | None = None,
    agent: str = "",
    approval: str = "",
    on_progress=None,
    all_pins: bool = False,
    why: str = "",
    previewer: PE.Previewer | None = None,
) -> O.Outcome:
    """Re-record the stale pin files; with ``check`` list them (exit 1 when any). ``all_pins``
    asks ONE approval for the whole stale set (AA-pins-regenerate-all).

    Ports and adapters: application layer; git via `adapters.git`, recipes via `services.pins`,
    the approval via `services.approvals`; `--all` helpers in `api.pin_all`."""
    only, all_pins = PA.scope(only, all_pins, verb)
    if isinstance(only, O.Outcome):
        return only
    if verb == "merge-driver":
        code = PM.merge_driver(target)
        return O.ok("pins", driver=True) if code == 0 else O.failed("pins", "no file to keep")
    # The working tree the caller stands in, not the primary checkout `repo` resolves to: a
    # pin file is re-recorded where the code under test is.
    primary = repo  # the event log lives here; `repo` becomes the caller's own tree below
    top = G.run(start, "rev-parse", "--show-toplevel") if start else None
    if top is not None and top.ok and top.out.strip():
        repo = Path(top.out.strip())
    cfg = Config.load(repo)
    if verb == "drivers":
        return _drivers(repo, cfg, check=check, install=install)
    if verb == "refresh-main":
        return _refresh_main(
            primary,
            repo,
            cfg,
            only=only,
            check=check,
            start=start,
            agent=agent,
            approval=approval,
            on_progress=on_progress,
            why=why,
        )
    if install:
        actions = PM.install(repo, cfg)
        if not actions:
            return O.nothing("pins", "nothing to install: no pin recipes, or already installed")
        return O.ok("pins", installed=actions)
    # The foreign-import refusal protects the *interactive* regenerate route, which re-records
    # transcript pins by running pytest (a foreign import would pin the guard's refusal, not the
    # real output — Bc28808f9c3) and the after-merge run in a PRIMARY checkout imported from a
    # foreign worktree (writing the primary's pins from foreign code). Only the after-merge hook
    # in a linked worktree is exempt: it re-records the recipes that allow it and the linked
    # worktree's hook is `_after_merge_note`'s job (Bf9931aed2b); refusing it dropped main's rows.
    foreign_refused = (
        _foreign_import_refusal()
        if verb == "regenerate" and not check and not (after_merge and _linked_worktree(repo))
        else None
    )
    if foreign_refused is not None:
        return foreign_refused
    refused = _skew_refusal(primary, repo, agent, check=check, after_merge=after_merge)
    if refused is not None:
        return refused
    return _regenerate_tail(
        primary,
        repo,
        cfg,
        only=only,
        check=check,
        after_merge=after_merge,
        verb=verb,
        agent=agent,
        approval=approval,
        on_progress=on_progress,
        all_pins=all_pins,
        why=why,
        previewer=previewer,
    )


def _refresh_main(
    primary: Path,
    repo: Path,
    cfg: Config,
    *,
    only: str,
    check: bool,
    start: Path | None,
    agent: str,
    approval: str,
    on_progress,
    why: str = "",
) -> O.Outcome:
    """`pins refresh-main`: the one lane that re-records main's stale pins (PIN-refresh-main).

    It takes the owner record (a second caller is refused naming the owner), finds the stale
    pins, re-records them one recipe after another through the ordinary `pins regenerate` route
    (so an agent still needs each recipe's approval, and a refused one stops the refresh with the
    owner kept: the lane comes back with the approval), and releases the record when nothing is
    left stale. ``--approval`` answers the first recipe re-recorded, an approval being one use of
    one recipe; ``--only`` refreshes just that recipe. Commit the files through the normal merge."""
    if check:  # read-only: who owns it, and what is stale; nothing is taken
        return _refresh_check(primary, repo, cfg, only)
    log, _cfg, _st = _load(primary, agent)
    me = log.agent_id
    base = DR.base_of(primary, repo, cfg)
    sha = W.rev(repo, base)
    held = PRM.read(primary, cfg)
    if held is not None and held.owner != me:  # said first: even a blind caller learns the owner
        return O.refused("pins", PRM.owned_by(held), owner=held.owner)
    if not sha:  # no commit to say which main this refresh is for: an owner record needs one
        return O.failed("pins", f"cannot resolve `{base}` to a commit: no refresh to own")
    taken = PRM.acquire(primary, cfg, owner=me, base=base, sha=sha)
    returning = taken.returning  # it already held the refresh: a wait for approvals
    if not taken.ok:
        return O.refused("pins", taken.reason, owner=taken.owner.owner if taken.owner else "")
    found = PN.regenerate(repo, cfg, check=True)  # all of them: what is left is main's
    if found.problem or found.failed:
        PRM.release(primary, me)
        return _regenerate_outcome(found, True)
    names = [p.name for p in found.stale]
    if not names:
        PRM.release(primary, me)
        why = f"no pin is stale at {base} ({sha[:12]}): nothing to refresh"
        if found.unavailable:
            why += "; could not finish: " + ", ".join(p.name for p in found.unavailable)
        return O.nothing("pins", why)
    PRM.note_stale(primary, cfg, me, names)
    if only and only not in names:
        if not returning:  # a call that re-records nothing must not hold the refresh it took
            PRM.release(primary, me)
        return O.nothing("pins", f"{only} is not stale; still stale on main: {', '.join(names)}")
    return _refresh_loop(
        primary, names, me, f"{base} ({sha[:12]})",
        only=only, start=start, agent=agent, approval=approval, on_progress=on_progress, why=why,
    )  # fmt: skip


def _refresh_check(primary: Path, repo: Path, cfg: Config, only: str) -> O.Outcome:
    """`pins refresh-main --check`: the stale pins, and the owner of the refresh when there is one."""
    out = _regenerate_outcome(PN.regenerate(repo, cfg, only=only, check=True), True)
    held = PRM.read(primary, cfg)
    if held is not None:
        out.data["owner"] = held.owner
        out.data["note"] = f"the refresh of main's pins is owned by {held.owner}"
    return out


def _refresh_loop(
    primary: Path,
    names: list[str],
    me: str,
    where: str,
    *,
    only: str,
    start: Path | None,
    agent: str,
    approval: str,
    on_progress,
    why: str = "",
) -> O.Outcome:
    """Re-record the stale ``names`` one recipe after another; the owner record is released when
    none is left, kept when a recipe was refused (the lane comes back with its approval)."""
    fixed: list[dict] = []
    left = list(names)
    for name in [n for n in names if not only or n == only]:
        out = pins_regenerate(
            primary,
            start=start,
            only=name,
            verb="regenerate",
            agent=agent,
            approval=approval if not fixed else "",
            on_progress=on_progress,
            why=why,
        )
        if out.exit != O.OK:
            data = {"owner": me, "fixed": [r["name"] for r in fixed], "remaining": left}
            if out.exit == O.REFUSED:
                return O.refused("pins", out.reason, pins=fixed, **data)
            PRM.release(primary, me)
            return O.failed("pins", f"{name}: {out.reason}", pins=fixed, **data)
        fixed += [p for p in out.data.get("pins", []) if p.get("regenerated")]
        left.remove(name)
    if not left:
        PRM.release(primary, me)
    got = ", ".join(r["name"] for r in fixed)
    return O.ok(
        "pins",
        pins=fixed,
        owner=me,
        fixed=[r["name"] for r in fixed],
        remaining=left,
        note=f"refreshed {got} at {where}" + (f"; still stale: {', '.join(left)}" if left else ""),
    )


def _drivers(repo: Path, cfg: Config, *, check: bool, install: bool) -> O.Outcome:
    """`pins drivers`: show the merge-driver lines; `--install` (the consent) writes them;
    `--check` verifies the merged baselines are still sorted and unique, no path has two
    merge attributes and the pinsregen driver is installed in this tree."""
    if check and install:
        return O.failed(
            "pins",
            "--check and --install are separate steps: run `ddflow pins drivers --install`, then `ddflow pins drivers --check` (MCP: ddflow_pins document=drivers install=true, then check=true)",
        )
    if check:
        bad = MD.check_baselines(repo, cfg) + MD.check_attributes(repo, cfg)
        return (
            O.failed("pins", "; ".join(bad))
            if bad
            else O.ok(
                "pins",
                note="baselines are sorted and unique; one merge attribute per path, the driver is installed",
            )
        )
    if install:
        gaps = [f"unavailable: {u}" for u in MD.plan(repo, cfg).unavailable]
        acts = MD.apply(repo, cfg)
        if acts:
            return O.ok("pins", installed=acts, note="\n".join(gaps))
        if gaps:  # a driver that could not be set up is not "already set up"
            return O.nothing("pins", "; ".join(gaps))
        return O.nothing("pins", "merge drivers already set up")
    p = MD.plan(repo, cfg)
    note = "\n".join(p.lines()) or "nothing to add: the merge drivers are already set up"
    if p.unavailable and p.empty():
        note = "\n".join(p.lines())  # the unavailable lines, never "already set up"
    if not p.empty():
        note += f"\nwrite these with: {MD.NEXT_CLI}  (MCP: {MD.NEXT_MCP})"
    return O.ok("pins", note=note)


def _foreign_import_refusal() -> O.Outcome | None:
    """``verb regenerate`` re-records pins by running the commands whose output they pin
    (the transcript recipes run pytest); a process that imported ddflow from a linked
    worktree would pin ``guard_foreign_launch``'s refusal — a path that differs per worktree
    and the commands' error, not their output — instead of the real transcript
    (Bc28808f9c3). Refuse here so a transcript pin is always re-recorded from the primary
    checkout, where the import is the caller's own code and the commands really run."""
    try:
        foreign = I.foreign_launch_root()
    except Exception:
        return None
    if foreign is None:
        return None
    # The command guard RUNS the caller's own tree (and a deliberate outside launch): its
    # transcript commands then import the caller's own code, so they would pin the real
    # output, never the guard's refusal (Bc28808f9c3). Only a foreign import the guard
    # would REFUSE must refuse regenerate.
    if _would_run(foreign):
        return None
    return O.refused(
        "pins",
        "refusing to regenerate pins: ddflow was imported from the linked worktree"
        f" {I.normalise_path(foreign.worktree)}; run `ddflow pins regenerate` from the"
        " primary checkout so a transcript pins the commands' real output, not the"
        " import guard's refusal",
    )


def _regenerate_tail(  # noqa: PLR0913 -- one keyword per regeneration facet
    primary: Path,
    repo: Path,
    cfg,
    *,
    only: str,
    check: bool,
    after_merge: bool,
    verb: str,
    agent: str,
    approval: str,
    on_progress=None,
    all_pins: bool = False,
    why: str = "",
    previewer: PE.Previewer | None = None,
) -> O.Outcome:
    """Regenerate (or check) the pin files, from the snapshot on."""
    files = PN.pin_files(repo, cfg)
    # `.gitattributes` is watched with the pins: the line sync_attributes adds is a regeneration
    # output, committed without a lease like the pin files (DX-pins-gitattributes-dirty).
    watched = [*files, ".gitattributes"]
    before = PW.snapshot(repo, watched) if not check else {}
    if after_merge:
        return _after_merge_note(primary, repo, cfg, before, watched, check=check)
    pending = None
    chosen = PA.chosen_recipes(repo, cfg, all_pins)
    if isinstance(chosen, O.Outcome):
        return chosen  # an unknown name or a recipes file that does not parse: before any request
    if not check and (unknown := _unknown_only(repo, cfg, only)) is not None:
        return unknown  # refused BEFORE any approval is asked or bound to the name (B332eccdbdb)
    # An agent re-records pins only with a valid approval; omitting ``--approval`` must not
    # bypass the pins-are-stale gate (B90b8d3fe89: the check used to apply only when an
    # approval WAS passed, so a bare agent `pins regenerate` re-recorded pins ungated). The
    # check runs BEFORE anything is written: a refused regenerate must touch nothing, not
    # even `.gitattributes` (roborev finding: the recipe write used to land first).
    if (
        (approval or AP.agent_marker(agent))
        and verb == "regenerate"
        and not check
        and not after_merge
    ):
        gate = _gate_for(
            primary, repo, cfg, all_pins, on_progress, agent, before, only, approval, why, previewer
        )
        if isinstance(gate, O.Outcome):
            return gate
        pending = gate
    # attributes follow the recipes (the hook is `--install`'s), even when the regeneration then
    # cannot run; what is written is reported. A refused `--only nosuch` writes nothing.
    attr_actions = [] if check else _follow_the_recipes(repo, cfg, only)
    tick = _lease_tick(primary, agent)
    rep = PN.regenerate(
        repo,
        cfg,
        only=only,
        recipes=PA.approved(pending, chosen),
        check=check,
        tick=tick,
        on_progress=on_progress,
        spend=_spend_under_lock(primary, agent, pending) if pending and pending.spend else None,
    )
    return _finish(
        primary,
        repo,
        cfg,
        rep,
        (before, watched),
        attr_actions,
        check,
        all_pins,
        pending,
        agent,
    )


def _finish(
    primary, repo, cfg, rep, snap, attr_actions, check, all_pins, pending, agent
) -> O.Outcome:
    """The outcome of a regeneration: record what was written, then diffs, warning, spend."""
    before, watched = snap
    stamp = pending.stamp if pending is not None else {}
    if not check:
        _record_written(primary, repo, before, watched)
    if rep.problem:
        return O.failed("pins", rep.problem)
    out = _regenerate_outcome(rep, check, attr_actions)
    if all_pins and not check:
        PA.attach_diffs(repo, cfg, out)
    _attach_behind_warning(out, primary, repo, cfg, check)
    if stamp and out.exit == O.OK and not check:
        _spend_deferred(primary, agent, pending, out)
        out.data["approval"] = stamp
    return out


def _gate_for(  # noqa: PLR0913, PLR0917 -- one argument per regeneration facet
    primary, repo, cfg, all_pins, on_progress, agent, before, only, approval, why="", previewer=None
):
    """The approval gate of a regeneration; with ``all_pins`` its request names the stale set."""
    listed = (
        PA.stale_set(repo, cfg, on_progress, _regenerate_outcome, all_pins) if all_pins else None
    )
    if isinstance(listed, O.Outcome):
        return listed
    return _regenerate_approval(
        primary,
        repo,
        agent=agent,
        before=before,
        only=only,
        approval=approval,
        listed=listed,
        why=why,
        previewer=previewer,
    )


def _unknown_only(repo: Path, cfg, only: str) -> O.Outcome | None:
    """The refusal for an ``--only`` name that is no recipe (the message `PN.regenerate` gives),
    else None; a broken recipes file is left for the regeneration itself to report."""
    if not only:
        return None
    try:
        names = {r.name for r in PN.load_recipes(repo, cfg)}
    except ValueError:
        return None
    if only in names:
        return None
    return O.failed("pins", f"no pin named {only!r} in {cfg.pins.recipes_file}")


def _after_merge_note(primary: Path, repo: Path, cfg, before, watched, *, check: bool) -> O.Outcome:
    """Run what the post-merge hook runs, on the ``after_merge`` route."""
    if _linked_worktree(repo):
        # a task worktree's merge of main: its pins are regenerated by `ddflow pins regenerate`
        # from the primary checkout, never by the hook running tests against the worktree's index
        # (B683c75d7b3). It must not be REFUSED as a foreign import first (Bf9931aed2b): that
        # refused message made the hook regenerate nothing, so main's rows were dropped.
        return O.ok(
            "pins",
            note="pins: post-merge hook skipped in a linked worktree; run `ddflow pins regenerate`"
            " from the primary checkout",
        )
    note = PM.after_merge(repo, cfg)
    _record_written(primary, repo, before, watched)
    return O.ok("pins", note=note)


def _approval_snapshot(
    repo: Path, cfg, *, only: str, before: dict[str, str | None]
) -> dict[str, str | None]:
    """The snapshot a `pins.regenerate` approval binds: the ``only`` recipe's own files when
    ``only`` names one (re-recording ANOTHER recipe then leaves this approval valid — B0609df6367),
    else the whole pin-file set a bare regenerate re-records. ``before`` is that whole set as
    recorded by the caller, kept verbatim for a bare run so a hand-filed request and the door
    agree byte for byte; the recipe's own files are re-snapshotted here for a named one."""
    if not only:
        return before
    try:
        chosen = next((r for r in PN.load_recipes(repo, cfg) if r.name == only), None)
    except ValueError:
        chosen = None
    return PW.snapshot(repo, chosen.files) if chosen is not None else before


def _recipe_untouched(primary: Path, repo: Path, cfg, only: str) -> bool:
    """Is recipe ``only`` here the primary checkout's own definition, and the recipes file
    unmodified in ``repo``? The standing rule `pins_regenerate` answers only for a recipe whose
    commands the agent has not edited (a changed `regen` runs whatever it says)."""
    try:
        mine = {r.name: r for r in PN.load_recipes(repo, cfg)}.get(only)
        trusted = {r.name: r for r in PN.load_recipes(primary, cfg)}.get(only)
    except ValueError:
        return False
    dirty = G.run(repo, "status", "--porcelain", "--", cfg.pins.recipes_file)
    return mine is not None and mine == trusted and dirty.ok and not dirty.out.strip()


def _trusted_recipes(primary: Path, repo: Path, cfg):
    """The recipes ``repo`` shares with the primary checkout, loaded ONCE (so the very objects
    checked are the ones the preview runs), or None when they differ or the file is modified.
    The preview runs recipe commands before anyone has consented, so only commands the trusted
    checkout already defines are run (the rule `_recipe_untouched` applies to the standing rule)."""
    try:
        mine = PN.load_recipes(repo, cfg)
        trusted = PN.load_recipes(primary, cfg)
    except ValueError:
        return None
    dirty = G.run(repo, "status", "--porcelain", "--", cfg.pins.recipes_file)
    return mine if mine == trusted and dirty.ok and not dirty.out.strip() else None


def _regenerate_approval(
    primary: Path,
    repo: Path,
    *,
    agent: str,
    before,
    only: str,
    approval: str,
    listed: dict[str, str] | None = None,
    why: str = "",
    previewer: PE.Previewer | None = None,
):
    """The pins-are-stale class route (verb pins.regenerate): consume an operator approval of
    re-recording ``before`` with ``only`` (``approval`` = request or id), else a person. Both an
    operator-granted answer and the standing rule's are deferred: the use is spent only once the
    recipe has actually re-recorded (Bebbcb8261c, B91ec37faa1)."""
    log, cfg, _st = _load(primary, agent)
    if not AP.agent_marker(agent):
        return O.refused("pins", "--approval is an agent's route; a person re-records directly")
    if (
        not approval
        and PO.PINS_RULE_ID in cfg.approvals.policy
        and not _recipe_untouched(primary, repo, cfg, only)
    ):
        approval = CN.REQUEST  # an edited recipe is never answered by a standing rule: a person is
    canon = Canon(
        verb="pins.regenerate",
        agent=log.agent_id,
        item=only,
        args={"only": only, **({"stale": PA.listing(listed)} if listed else {})},
        state=APCS.pins_state(_approval_snapshot(repo, cfg, only=only, before=before)),
    )
    if approval and approval != CN.REQUEST:
        # An operator-granted approval is one use: validate it here for an early refusal, and
        # spend it only inside the per-tree lock, once a stale recipe is about to re-record
        # (B91ec37faa1). A concurrent regeneration refuses the lock and re-records nothing, so
        # the use stays available; the single use cannot cover two re-recordings.
        d = CN.check(log, canon, approval, cfg=cfg)
        if not d.ok:
            return O.refused("pins", d.message)
        return _PendingSpend(
            d.stamp, spend=approval, canon=canon, names=None if listed is None else tuple(listed)
        )
    decision = CN.operator_gate(
        log,
        cfg,
        canon,
        approval_id=approval,
        reason=why,
        defer=True,
        extra=_evidence_for(primary, repo, cfg, _st, log.agent_id, only, previewer),
    )
    if not decision.ok:
        return O.refused("pins", decision.message)
    return _PendingSpend(decision.stamp, names=None if listed is None else tuple(listed))


def _evidence_for(
    primary: Path, repo: Path, cfg, st, agent: str, only: str, previewer
) -> Callable[[], list[str]]:
    """The request's evidence lines, computed only when a NEW request is filed: the item(s) the
    agent holds and the diff the regeneration would write (PIN-request-evidence)."""

    def lines() -> list[str]:
        now = time.time()
        items = tuple(
            i.id
            for i in st.items.values()
            if i.lease is not None
            and i.lease.holder == agent
            and i.lease.live(now, cfg.lease.grace_s)
        )
        if not cfg.pins.evidence_preview:
            prev = PE.Preview(unavailable="[pins].evidence_preview is off")
        elif (trusted := _trusted_recipes(primary, repo, cfg)) is None:
            prev = PE.Preview(
                unavailable="the recipes file differs from the primary checkout's: its commands "
                "are not run before a person has decided"
            )
        else:
            prev = (previewer or PE.ScratchPreviewer()).preview(
                repo, cfg, only=only, recipes=trusted, tick=_lease_tick(primary, agent)
            )
        return PE.evidence_lines(
            prev, items=items, max_lines=cfg.pins.evidence_lines, chars=cfg.approvals.reason_chars
        )

    return lines


@dataclass(frozen=True)
class _PendingSpend:
    """An approval validated but not yet spent; its use is spent only once a recipe has
    actually re-recorded (Bebbcb8261c, B91ec37faa1)."""

    stamp: dict
    #: An operator-granted approval id spent INSIDE the per-tree lock once a stale recipe is
    #: about to re-record, re-validated with ``canon`` ("" = a standing rule answered deferred,
    #: spent by ``PO.consume_policy`` once a recipe actually re-recorded).
    spend: str = ""
    canon: Canon | None = None
    #: With ``--all``: the stale pins the approval names; only these are re-recorded.
    names: tuple[str, ...] | None = None


def _spend_under_lock(primary: Path, agent: str, pending: _PendingSpend) -> Callable[[], str]:
    """The `pins.regenerate` ``spend`` callback for pending ``spend``: spend the operator-granted
    approval (one use, under the log lock) INSIDE the per-tree lock, once a stale recipe is about
    to re-record. "" when it lands, else the refusal -- a run that reaches the lock after the
    single use went somewhere else is refused before re-recording anything (B91ec37faa1)."""

    def spend_once() -> str:
        log, cfg, _st = _load(primary, agent)
        spent = CN.spend(log, pending.canon, pending.spend, cfg=cfg)
        return "" if spent.ok else spent.message

    return spend_once


def _spend_deferred(primary: Path, agent: str, pending: _PendingSpend, out: O.Outcome) -> None:
    """Spend a deferred standing-rule pins `stamp` only once a recipe has ACTUALLY re-recorded: a
    current pin or a refused/failed recipe re-records nothing, so the single use stays available
    for the retry (Bebbcb8261c)."""
    if not pending.stamp.get("deferred") or not any(
        p.get("regenerated") for p in out.data.get("pins", []) if isinstance(p, dict)
    ):
        return
    log, _cfg, _st = _load(primary, agent)
    PO.consume_policy(
        log,
        pending.stamp["ask"],
        agent=log.agent_id,
        verb=PO.PINS_VERB,
        digest=pending.stamp["digest"],
    )


def _follow_the_recipes(repo: Path, cfg, only: str = "") -> list[str]:
    """Add the `merge=pinsregen` line of every recipe file `.gitattributes` lacks, when the
    project uses the driver at all and ``only`` (if given) names a recipe; the lines written."""
    attrs = repo / ".gitattributes"
    if not (attrs.exists() and "merge=pinsregen" in attrs.read_text("utf-8")):
        return []
    try:
        if only and only not in {r.name for r in PN.load_recipes(repo, cfg)}:
            return []
    except ValueError:  # recipes that do not parse: the run reports it
        return []
    return PM.sync_attributes(repo, cfg)


def _skew_refusal(
    primary: Path, repo: Path, agent: str, *, check: bool, after_merge: bool
) -> O.Outcome | None:
    """The refusal when an older binary would re-record pins, else None. A check writes
    nothing, and a post-merge hook in a linked worktree is also not refused (the after-merge
    route is safe from a worktree, Bf9931aed2b): neither is a skew refusal."""
    if check or (after_merge and _linked_worktree(repo)):
        return None
    reason = _older_binary_refusal(primary, agent)
    return O.refused("pins", reason) if reason else None


def _older_binary_refusal(primary: Path, agent: str) -> str:
    """Why this ddflow must not re-record pins, "" when it may: the log was worked on by a
    NEWER ddflow, whose pin outputs (brief, knob table, transcripts) this one would
    re-record differently, a PATCH behind included (B-path-ddflow-version-skew-noise). The
    skew policy and a recorded session override apply as for `adopt`. The message names the
    cause: usually a stale `ddflow` on PATH, not the project's own."""
    try:
        log, _cfg, _st = _load(primary, agent)
        log.check_skew()
    except SkewRefused as exc:
        return (
            f"pins regenerate refused: the `ddflow` running is older than the log's "
            f"(a stale ddflow on PATH?) and would re-record the pins differently. {exc}"
        )
    except Exception:  # a log this cannot read is not a version skew to refuse on
        return ""
    return ""


def _behind_warning(primary: Path, repo: Path, cfg) -> str:
    """A warning when a re-recording runs on a tree behind its base: the pins it writes may
    record drift from the out-of-date base along with this item's own change, and nothing
    else says the branch lags the base (Bf4ee89e08e)."""
    try:
        base = DR.base_of(primary, repo, cfg)
    except Exception:  # an unreadable log is not a reason to fail the regeneration
        return ""
    if not base:
        return ""
    n = G.run(repo, "rev-list", "--count", f"HEAD..{base}")
    if not n.ok or not n.out.isdigit() or int(n.out) <= 0:
        return ""
    return (
        f"ddflow: this branch is {n.out} commit(s) behind `{base}`: pins regenerated here "
        "may record drift from the out-of-date base along with this item's own change. "
        f"Merge `{base}` first when the drift is not this item's."
    )


def _attach_behind_warning(out: O.Outcome, primary: Path, repo: Path, cfg, check: bool) -> None:
    """Put the behind-base warning on a re-recording's note, off the ``--check`` route too."""
    if check or out.exit != O.OK:
        return
    warn = _behind_warning(primary, repo, cfg)
    if warn:
        out.data["note"] = warn


def _linked_worktree(repo: Path) -> bool:
    """True when ``repo`` is a linked worktree: its ``.git`` is a gitfile that points into ``<common>/.git/worktrees/`` (a separate-git-dir
    checkout or a submodule is not one). Read
    from the path, not from git, so a stray GIT_DIR in the environment cannot change the answer."""
    try:
        text = (repo / ".git").read_text()
    except OSError:  # a directory, or no .git
        return False
    return text.startswith("gitdir:") and "/.git/worktrees/" in text.replace("\\", "/")


def _record_written(primary: Path, repo: Path, before, files) -> None:
    """The lease-free commit of what was just re-recorded (B1579b8a1a9). The record sits in the
    primary checkout, which is where the commit hook reads it from. Best effort: a record that
    cannot be written costs the exemption, never the regeneration that succeeded."""
    try:
        PW.record(primary, PW.written(repo, before, files))
    except (OSError, LockTimeout):
        pass


def _regenerate_outcome(rep, check: bool, attributes: list[str] | None = None) -> O.Outcome:
    """The outcome of a run: failed when a recipe failed (or, with ``check``, is stale); nothing
    (exit 2, could not run) when a recipe could not finish; ok otherwise."""
    rows = [
        {
            "name": p.name,
            "files": list(p.files),
            "stale": p.stale,
            "regenerated": p.regenerated,
            "error": p.error,
            **({"unavailable": p.unavailable} if p.unavailable else {}),
        }
        for p in rep.pins
    ]
    extra = {"resolved": rep.resolved} if rep.resolved else {}
    if attributes:  # .gitattributes is tracked: say what was written, it is not a stray change
        extra["attributes"] = attributes
    if rep.failed:
        return O.failed(
            "pins", "; ".join(f"{p.name}: {p.error}" for p in rep.failed), pins=rows, **extra
        )
    if check and rep.stale:
        return O.failed(
            "pins",
            "stale pins: "
            + ", ".join(p.name for p in rep.stale)
            + ". `ddflow pins regenerate` re-records them",
            pins=rows,
        )
    if rep.unavailable:
        why = "; ".join(f"{p.name}: {p.unavailable}" for p in rep.unavailable)
        return O.nothing("pins", f"could not finish: {why}", pins=rows, **extra)
    return O.ok("pins", pins=rows, **extra)


def _lease_tick(repo: Path, agent: str):
    """(a tick renewing every live lease the caller holds, its interval) while the recipes
    run, or None: regenerating pins runs the whole snapshot suite, minutes long."""
    try:
        log, cfg, st = _load(repo, agent)
    except Exception:
        return None
    tick, every = LK.for_holder(log, cfg, st)
    return (tick, every) if tick is not None else None
