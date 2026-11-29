"""`complete`: finish an item, refusing on an incomplete pipeline unless forced; then complete the umbrellas above it.

Part of `ddflow.api.lifecycle.complete`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ....core import outcome as O
from ....core.events import parse_changelog
from ....core.model import fold
from ....infra import worktree as W
from ....services import completion as CM
from ....services import gate_accept as GA
from ....services import leases as L
from ....services import ledger as LG
from ....services import phase_release as PR
from ....services import progress_line as PL
from ....services import session_note_report as FNR
from ....services import umbrella as UM
from ....services import verify_shas as VS
from ....services.export import refresh as RF
from ....services.gates import skip_followup as SF
from ..._base import _load_fresh
from ...bug_reopen import refile_reported
from ...report import item_report
from ...schedule_tick import lazy as _schedule_tick
from .._common import _chore_base, _chore_event, _require
from ..author import (
    _author_event_identity,
    _author_model,
    _recorded_identity,
    _remember_declared_model,
)
from ..heartbeat import _commit_events, _inbox, _waiters
from ..planning import plan_for
from .approval import (
    _ask_hint,
    _auto_complete_unavailable,
    _only_unavailable,
    _override_by_approval,
    _person_force,
    _spend_deferred,
)
from .checks import _failed_review, _na_map, _phase_suite, _refuted_extra, _umbrella_children
from .closing import _close_arg_refusal, _close_bugs, _phase_end_self_assessment
from .dispose import _dispose


def _closing_tail(hard: bool, agent: str, it, gates: list[str], cfg=None) -> str:
    """The close after the blockers: what lifts them. `gate_accept.person_only` names the route
    for a person-only baseline-red partial ("Do NOT request an approval: ... `ddflow approve`"),
    so the agent `_ask_hint` tail ("ask the operator to override these in chat") is dropped when
    one of the unmet gates is that one (B-complete-refusal-contradicts-approval-advice)."""
    if hard:
        return "--force does not lift the review-gate blocker above."
    if any(GA.person_only(it, g, cfg) for g in gates):
        return "--force overrides, and the override is recorded."
    return "--force overrides, and the override is recorded." + _ask_hint(agent)


def _check_report(item: str, v, hard: list[str], it, agent: str, cfg=None) -> O.Outcome:
    """The `--check` answer (B7372065218): the completion's verdict, read-only.

    Exit 0 when nothing is unmet, 1 when conditions remain (and which policy would grant the
    override), never a completion. `check_only` switches the MCP reply to the full data
    (the blockers must reach the caller), the same marker the `add` dry run carries. ``hard``
    (a failed review, an unmerged own branch) is never force-liftable, so it makes the check
    report met too -- otherwise an item whose only remaining blocker is its unmerged branch
    reads as "may complete" (exit 0) when a real completion would refuse."""
    blockers = list(v.blockers)
    not_in_blockers = [h for h in hard if h not in blockers]
    data = {
        "id": item,
        "check_only": True,
        "may_complete": not blockers and not hard,
        "blockers": blockers,
        "hard": list(hard),
        "unmet_gates": list(v.unmet_gates),
        "coverage_gaps": list(v.coverage_gaps),
        "coverage_note": v.coverage_note,
        "warnings": list(v.warnings),
        "independence": v.independence,
    }
    if not blockers and not hard:
        return O.ok("item.checked", **data)
    lines = [f"{len(blockers) + len(not_in_blockers)} unmet condition(s) for {item}:"]
    lines += [f"  - {b}" for b in blockers]
    lines += [f"  - {h}" for h in not_in_blockers]
    if hard:
        lines.append(
            "None of these is lifted by --force or an approval: satisfy them on the record."
        )
    elif _only_unavailable(v, it, cfg):
        lines.append(
            "What policy would grant it: the standing `complete_unavailable` rule answers a "
            "completion whose only unmet required gates are unavailable/partial/skipped."
        )
    else:
        lines.append(_closing_tail(False, agent, it, list(v.unmet_gates), cfg))
    return O.failed("item.checked", "\n".join(lines), **data)


def _same_recorded_landing(repo: Path, it, candidate: str, resolved: str) -> bool:
    """Whether ``resolved`` is this exact landing or its on-base patch-equivalent twin."""
    known = W.rev(repo, candidate)
    if resolved in (candidate, known):
        return True
    # Reuse verify_shas' identity rule, but compare only the two candidates rather than
    # running its 400-commit search for an object I already have. An unreachable old commit
    # cannot be diffed here and therefore cannot establish a twin; it stays a mismatch.
    base = getattr(it, "base", "") or W.default_branch(repo)
    if not known or not VS._is_ancestor(repo, resolved, base):
        return False
    wanted = VS._patch_id(repo, candidate)
    return bool(wanted and wanted == VS._patch_id(repo, resolved))


def _validated_completion_sha(repo: Path, it, sha: str) -> tuple[str, str, str]:
    """Return (resolved, refusal, warning) for an explicit completion SHA.

    An on-base patch-equivalent of a readable recorded landing is the same work, not a typo.
    ``landed_after`` is accepted alongside ``merged_sha`` across local, pull-request and older
    forms. An item with neither can complete without merging, but the object must be a commit.
    VF-verify-shas chose a warning for a real non-matching commit; only a non-commit is refused.
    """
    if not sha:
        return "", "", ""
    resolved = W.rev(repo, sha)
    if not resolved:
        return "", f"{sha!r} names no commit in this repository", ""
    recorded = {candidate for candidate in (it.merged_sha, it.landed_after) if candidate}
    # Missing candidates still cannot match every commit vacuously. A real mismatch is made
    # visible rather than silently accepted, exactly as the original verify-shas design decided.
    matching = {
        candidate for candidate in recorded if _same_recorded_landing(repo, it, candidate, resolved)
    }
    if recorded and not matching:
        expected = ", ".join(sorted(candidate[:12] for candidate in recorded))
        warning = (
            f"{sha!r} resolved to {resolved[:12]}, which does not match this item's "
            f"recorded landing {expected}. If that was the wrong completion argument, correct "
            f"the new record with `ddflow correct {it.id} --field sha --text SHA --reason WHY`."
        )
        return resolved, "", warning
    return resolved, "", ""


def complete(  # noqa: PLR0912, PLR0913, C901 -- one keyword per completion facet; the verdict is one story
    repo: Path,
    item: str,
    *,
    sha: str = "",
    force: bool = False,
    model: str = "",
    agent: str = "",
    changelog: str = "",
    regression_test: str | list[str] = "",
    mutation: dict[str, str] | None = None,
    called_from: Path | None = None,
    shell_cwd: Path | None = None,
    approval: str = "",
    lint_exempt: str = "",
    check: bool = False,
) -> O.Outcome:
    """Finish an item, refusing on an incomplete pipeline unless forced.

    ``check`` (B7372065218): a read-only preview of the same verdict a completion would
    judge. It writes nothing and never completes: it prints the unmet conditions, the
    approvals a person would have to give, and which standing policy would grant the
    override. Exit 0 = nothing unmet, 1 = unmet conditions, 2 = could not run. The lone
    `--regression-test` blocker is left in place (a check closes no bug).

    ``approval`` (RA-consume-sites-3): an agent may not use `--force`, but it may spend an
    operator's approval of exactly these unmet conditions (`--approval request` files the
    request, the operator answers it in chat, `--approval ID` completes with the override
    recorded and the approval's stamp). A failed review gate is never lifted this way either.

    The rule-set lives in `services.completion`. This decides only what to DO with the
    verdict, and records the override when one is taken — an unrecorded `--force` is a
    pipeline that was never really enforced.

    ``lint_exempt`` (Be5610bf732) is the same close as `bug fixed --lint-exempt`: the reason a
    CI-filed lint bug has no test; it goes through `bug_fixed`, so the same refusals apply.

    ``regression_test`` closes the open bugs this item was filed to fix (its `fixes`,
    `CM.open_bugs_of`; never a bug merely reported against it, B7bdcc6b212) through `bug_fixed` -- the same refusals: a test must be named and
    must exist. The verdict is judged FIRST, with that one blocker lifted: a completion
    refused for anything else closes no bug (the bug closes when the task completes, not
    when the command is typed), and the flag on an item that fixes no open bug is refused
    rather than dropped on the floor.
    """

    entry: dict[str, Any] = {}
    if changelog:
        try:
            entry = parse_changelog(changelog)
        except ValueError as e:
            return O.failed("item.completed", str(e), id=item)
    # `_load_fresh`, never `_load`: a completion judges the item's CURRENT kind and
    # pipeline, and `_load` returns a scope-cached fold -- the MCP handshake's read burst
    # folds the log once and reuses it, so a `ddflow update --kind doc` appended since then
    # is invisible to it and the old pipeline (unit_tests) still blocks (Bf0a1039f9f). The
    # CLI is a fresh process every time and never hit this; the in-process MCP server did.
    log, cfg, st = _load_fresh(repo, agent)
    force = _person_force(force, agent)
    it = _require(st, item, "item.completed", cfg.lease.grace_s, log.clone_id(create=False))
    # B2809f4213b: a contested claim is settled by `resolve`, not by finishing
    refusal = (
        it if isinstance(it, O.Outcome) else L.contest_refusal(it, "item.completed", "completed")
    )
    if refusal is not None:
        if check:
            return O.nothing("item.checked", refusal.reason, check_only=True, id=item)
        return refusal
    umbrella = _umbrella_children(st, it)
    closed: list[str] = []
    tests = [regression_test] if isinstance(regression_test, str) else list(regression_test)
    closing = [t for t in tests if t.strip()] or [lint_exempt.strip()] * bool(lint_exempt.strip())
    pending = CM.open_bugs_of(st, item, cfg)
    bad = _close_arg_refusal(repo, item, closing, pending, tests, lint_exempt, regression_test)
    if bad is not None:
        return bad
    validated_sha, sha_error, sha_warning = _validated_completion_sha(repo, it, sha)
    if sha_error:
        if check:
            return O.failed(
                "item.checked",
                sha_error,
                id=item,
                check_only=True,
                may_complete=False,
                blockers=[sha_error],
                hard=[],
                unmet_gates=[],
                coverage_gaps=[],
                coverage_note="",
                warnings=[],
                independence="",
            )
        return O.refused(
            "item.completed",
            f"{sha_error}; no completion was recorded. A wrong completion SHA already on "
            f"record can be corrected with `ddflow correct {item} --field sha --text SHA "
            "--reason WHY`.",
            id=item,
        )
    if validated_sha:
        sha = validated_sha

    # The author is whoever completes; the model it declared at `session start` is its
    # model unless it says otherwise here (B7a5c63e3d2). Both surfaces arrive here, so
    # CLI and MCP default alike -- MCP's `clientInfo` names the harness, not a model.
    model, model_source = _author_model(st, log.agent_id, model, cfg)
    recorded, family_only = _recorded_identity(model, model_source, cfg)
    # ONE builder for both outlets -- the caller-facing `base` dict and the durable
    # event spread the SAME dict, so the two cannot drift apart (they once re-derived
    # the key and value each on their own; roborev flagged the drift class).
    author_identity = _author_event_identity(recorded, model_source, family_only)
    # No --sha: the commit `merge` recorded is the landing (the fold keeps it either
    # way), so report it rather than an empty string (B9f8019c521).
    sha = sha or it.merged_sha
    # An umbrella's gates get a rolled-up outcome naming its sub-tasks (Bd37a921536).
    judge = UM.verdict if umbrella else CM.verdict
    v = judge(
        st,
        cfg,
        item,
        repo=repo,
        model=model,
        **({"log": log, "kids": umbrella} if umbrella else {}),
    )
    v.warnings += [sha_warning] if sha_warning else []
    v.blockers += [b for b in (_phase_suite(repo, cfg, log, st, it, agent),) if b]
    hard = _failed_review(repo, cfg, st, item, v, umbrella)
    hard += CM._own_branch_unmerged(st, cfg, it, repo)
    if check:
        return _check_report(item, v, hard, it, agent, cfg)
    if closing:
        # The one blocker the flag is about to clear; every other one still stands.
        v.blockers = [b for b in v.blockers if not b.startswith(CM.OPEN_BUG_BLOCKER)]
    base: dict[str, Any] = {
        "id": item,
        "sha": sha,
        **author_identity,
        "independence": v.independence,
        # BOTH surfaces, always. This used to print only in human mode, so an agent over
        # MCP -- which is always JSON -- completed the item and was never told a gate had
        # not run: the one fact most worth surfacing, invisible on precisely the surface
        # that needed it.
        "coverage_gaps": v.coverage_gaps,
        "note": v.coverage_note,
        "warnings": v.warnings,
        "blockers": v.blockers,
        "bugs_closed": closed,
        **_chore_base(v),
    }
    # With bugs still to close, the approval is only VALIDATED here and spent below once they
    # closed: a closure `bug fixed` refuses must not cost the operator's single use.
    later = bool(closing and pending)
    force, stamp, denied = _override_by_approval(
        log, cfg, item, v, hard, force, approval, agent, base, spend=not later
    )
    if denied is not None:
        _remember_declared_model(st, log, cfg, model, model_source)
        return denied
    if hard and force:
        _remember_declared_model(st, log, cfg, model, model_source)
        return O.refused(
            "item.completed",
            f"cannot complete {item}, and --force does not lift this:\n"
            + "\n".join(f"  - {b}" for b in hard),
            forced=False,
            **base,
        )
    force, stamp = _auto_complete_unavailable(log, cfg, it, v, hard, approval, agent, force, stamp)
    if not v.may_complete and not force:
        _remember_declared_model(st, log, cfg, model, model_source)
        return O.refused(
            "item.completed",
            f"cannot complete {item} — {len(v.blockers)} unmet condition(s):\n"
            + "\n".join(f"  - {b}" for b in v.blockers)
            + f"\n\n`ddflow gate status {item}` shows the pipeline. "
            + _closing_tail(hard, agent, it, v.unmet_gates, cfg),
            forced=False,
            **base,
        )
    forced = bool(v.blockers and force)
    # Who set the conditions aside (B650483d96e): a standing rule, an operator's approval or
    # the --force flag -- `forced` alone read as the agent forcing what a rule answered.
    who = {"override_by": LG.override_by(stamp)} if forced else {}
    if closing:
        # Only now, with the completion going through: a refusal above closed nothing.

        failed = _close_bugs(repo, item, pending, closed, tests, mutation, lint_exempt, agent)
        if failed is not None:
            _remember_declared_model(st, log, cfg, model, model_source)
            return failed
        base["bugs_closed"] = closed
        # validated above; the bugs closed, so the approval is spent now
        stamp, denied = (
            _spend_deferred(log, cfg, item, v, hard, approval, agent, base, stamp)
            if later
            else (stamp, None)
        )
        if denied is not None:
            _remember_declared_model(st, log, cfg, model, model_source)
            return denied
    # BEFORE the completion event: a crash between the two leaves the reports with tasks
    # of their own and the item still completable, never stranded on a done task.

    refiled = refile_reported(log, cfg, item, CM.reported_against(st, item, cfg))
    waiting = _waiters(repo, item)  # before the release: see `release`

    log.append(
        "item.completed",
        item,
        {
            "ledger": LG.git_facts(repo, sha, it),
            "sha": sha,
            "kind": it.kind,
            "forced": forced,
            "overridden": v.blockers if force else [],
            **who,
            **stamp,
            # Optional, like `changelog`: the sub-tasks a settled umbrella completed with.
            **({"umbrella": umbrella} if umbrella else {}),
            # Optional (B-complete-requires-model-even-when-recorded): the author model
            # this judged against, and where it came from. The flag path has no session
            # record to carry the id, so the event names both for any known source. A
            # family-only author ([agent].family, a bare family after --model) records
            # `author_family` instead: the family only, never a model id (DX-author-family).
            **author_identity,
            # Optional (D-export (4)): an absent key is the old shape, so an older ddflow
            # folds this event exactly as before.
            **({"changelog": entry} if entry else {}),
            **_chore_event(v, st, cfg, it, repo),
            # Optional, additive (no new event kind): the gates the ACTUAL diff excused,
            # {gate: why}, so a required gate that did not run is accounted for on the
            # durable record (B-na-required-gate). Absent = none excused.
            **({"not_applicable": _na_map(v.na_evidence)} if v.na_evidence else {}),
        },
    )
    L.release(log, item, note="completed")
    SF.settle_completed(log, st, cfg, item)
    said = _final_report_note(repo, item, agent)
    extra: dict[str, Any] = {"bugs_refiled": refiled}
    if said:
        # AM-final-report-note: "a crashed agent with no report records nothing and says
        # so" -- the completion names why it recorded nothing instead of staying silent.
        extra["final_report"] = said
    extra.update(_dispose(repo, cfg, log, item, (called_from, shell_cwd)))
    extra.update(_refuted_extra(st, item))

    # The item is complete and released by now: a report that cannot be built must
    # never make that look like a failed completion.
    try:
        after = fold(log.read_all(), strict=False)
        # What `next` would offer now, not the bare queue: the block names it as "Next".
        progress = PL.report(
            after,
            cfg,
            item,
            plan=plan_for(repo, log, cfg, after, purpose="view", agent=log.agent_id),
        )
    except Exception as e:  # informational only, see above
        progress = f"(progress report unavailable: {type(e).__name__}: {e})"
    if progress:
        extra["progress"] = progress
    if it.kind == "phase":  # [export].refresh = phase_close
        extra.update(PR.release_after_phase(repo, cfg, log, it.id))
        rr = RF.refresh_selected(repo, "phase_close", cfg=cfg)
        if rr.outcomes:
            extra["export_refresh"] = {**rr.data(), "summary": rr.summary()}
        _phase_end_self_assessment(repo, changelog, agent, extra)
    # A split task "completes when its children do" (B651a63e574): the last sub-task's
    # completion completes its umbrella, and that one's, up the chain.
    extra.update(_complete_umbrellas_above(repo, log, cfg, item, agent))
    _schedule_tick(
        repo, via="complete", agent=agent
    )  # lazy, never raises; its events ride the commit
    extra.update(_commit_events(log, cfg, f"complete {item}", "complete"))
    extra.update(_inbox(repo, cfg, cfg.agent.id or log.agent_id, consume=False))
    return O.ok("item.completed", forced=forced, woke=waiting, **who, **base, **extra)


def _final_report_note(repo: Path, item: str, agent: str) -> str:
    """Record the final report as a session note, best-effort: a report that cannot be built
    must never make the completion look failed (AM-final-report-note). Returns the text the
    completion says when NOTHING was recorded (a crashed agent), else ""."""
    try:
        rep = item_report(repo, item=item, agent=agent)
        fr = FNR.record(repo, item, agent=agent, report_body=(rep.data.get("text") or ""))
    except FNR.SOFT_ERRORS as exc:  # informational only; say so instead of staying silent
        return f"no final report recorded ({type(exc).__name__})"
    return fr.reason if fr.exit and fr.kind == "final.report" else ""


def _complete_umbrellas_above(repo: Path, log, cfg, item: str, agent: str) -> dict[str, Any]:
    """Complete the task umbrella just above ``item`` if this completion settled it --
    through `complete` itself, so it is recorded like any completion and climbs on from
    there. ``{"umbrellas_completed": [...]}``, plus ``umbrella_refused`` with the reason
    when that umbrella's own completion was refused (an open bug it was filed to fix):
    the caller's success must not hide an umbrella left open."""
    st = fold(log.read_all(), strict=False)
    parents = st.ancestors(item)
    if not parents or not _umbrella_children(st, parents[0]):
        return {"umbrellas_completed": [], "umbrella_refused": {}}
    up = parents[0].id
    done = complete(repo, up, agent=agent)
    if done.exit != O.OK:
        return {"umbrellas_completed": [], "umbrella_refused": {up: done.reason}}
    return {
        "umbrellas_completed": [up, *done.data.get("umbrellas_completed", [])],
        "umbrella_refused": dict(done.data.get("umbrella_refused") or {}),
    }
