"""The review entry points: one gate, or several gates in one call."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from ...core import outcome as O
from ...infra import worktree as W
from ...services import gates as GD
from ...services import prompts as P
from ...services import review as RV
from ...services import review_exclude as REX
from ...services import review_manifest as RM
from ...services.approvals import consume as CN
from ...services.gates import running as RUN
from ...services.gates.reviewed_paths import REVIEWED_PATHS_FIELD
from ...services.gates.rounds import delta_rounds as _delta_rounds
from ...services.review import lens as LENS
from ...services.review import retry as RT
from ...services.review.snapshot import (
    _capture_review_edits,
    _reviewer_snapshot,
    being_written,
    pause,
)
from .._base import _load
from ..gates import item_tree
from ..lifecycle.author import _author_model
from ..review_supersede import round_evidence
from .context import (
    _BACKGROUND_HINT,
    _converges,
    _floor_for,
    _with_guidance,
    _with_previous_findings,
)
from .delta import _head_of, is_followup, with_earlier_work
from .diff import (
    _review_source,
    _ReviewSource,
    diff_for,  # noqa: F401  (legacy alias read by callers and tests)
)
from .failover import misnamed, nobody_asked
from .failover import run_reviewers as _run_reviewers
from .findings import _announce_rerun
from .gate import (
    _claim_or_refuse_twin,
    _early_refusal,
    _ends_on_signal,
    _intent_missing,
    _log_started,
    _misplaced,
    _name_the_item,
    _record_review,
    _review_gate_names,
    _say_selection,
    _unknown_item,
    review_gate_refusal,
)
from .records import (
    PROGRESS_EVERY_S,
    _finding_rows,
    _gate_outcome,
    _item_intent,
    _lease_ticker,
    _prior_evidence,
    _record,
    _say_result,
)
from .reviewers import _ReplyFile
from .run_combined import (  # noqa: F401  (legacy aliases; the service resolves callers back through this module)
    _LENSES,
    _any_gate_over_cap,
    _any_out_of_rounds,
    _approved_forced_order,
    _changed_lines,
    _charged_line,
    _combined_change_lines,
    _review_combined,
    _review_each,
    _review_gates,
    _risky_files,
    _rounds_for,
    _same_reviewers,
    _unapproved_forced_preflight,
)
from .run_reviewers import (  # noqa: F401  (the names this module's callers and tests still read here)
    _TIER_RANK,
    _drop_author_model,
    _empty_diff_report,
    _failing_reviewer,
    _fam,
    _heard_first,
    _identifying_reviewer,
    _note_degraded,
    _order_cross_family_first,
    _round_stop,
    _shed_degraded,
    _without_author_model,
)
from .scope import _cite_grant, _mark_partial_retry, _scope
from .second import second_for
from .tier import _tier_evidence
from .triaging import _reviewed_snapshot, _why_outcome


@_ends_on_signal
def review(  # noqa: PLR0913 -- what to diff is one of commit | branch | the item's tree, and called_from says where the caller stands
    repo: Path,
    *,
    gate: str = "critic",
    item: str = "",
    intent: str = "",
    context: str = "",
    base: str = "",
    on_progress: Callable[[str], None] | None = None,
    commit: str = "",
    branch: str = "",
    called_from: Path | None = None,
    agent: str = "",
    chunks: list[int] | list[str] | str | None = None,
    delta: bool = False,
    force: bool = False,
    reason: str = "",
    approval: str = "",
    full: bool = False,
    exclude: str = "",
    include_pinned: bool = False,
) -> O.Outcome:
    """Run the reviewers configured for `gate`, and record the outcome against `item`.

    `gate` may name several gates, comma-separated (`rubber_duck,critic`): under
    `[review].combined_under_lines` changed lines that is ONE review recorded for each,
    otherwise one review per gate (`_review_gates`, decision D-gate-economy 2).
    One gate is `_review_gate`, whose docstring has the rest.
    """
    args = dict(locals())  # first: every later local would leak into the kwargs
    if (refused := _unknown_item(repo, item, agent, gate)) is not None:  # a refusal is falsy
        return refused
    refused = _misplaced(repo, item, agent, gate, branch, commit, called_from, force, reason)
    if refused is not None:  # a refusal is falsy
        return refused
    _log, cfg, state = _load(repo, agent)
    if (
        refused := review_gate_refusal(repo, item, gate, definitions=GD.load_gates(repo, cfg))
    ) is not None:
        return refused
    asked = _review_gate_names(gate)
    taken = _head_of(repo, state.items.get(item), branch, commit)
    marker, twin_refusal = _claim_or_refuse_twin(repo, item, taken)
    if twin_refusal is not None:  # a refusal is falsy
        return twin_refusal
    try:
        if len(asked) > 1:
            return _review_gates(asked, args)
        return _review_gate(**{**args, "gate": asked[0]})
    finally:
        RUN.clear_started(marker)


def _review_edits(revs, tree: Path, head: str, source: _ReviewSource | None, delta: bool):
    if head and source is not None and source.refusal is None and not source.branch and revs:
        return _capture_review_edits(
            tree,
            head,
            include_untracked=source.worktree is None and not delta,
            exclude=source.exclude,
        )
    return None


def _captures_delta(it, gate: str, chunks, base: str, delta: bool) -> bool:
    if delta:
        return True
    if it is None or not chunks or base:
        return False
    return bool(_prior_evidence(it.gates.get(gate)).get("delta_from"))


@contextmanager
def _frozen_review_source(
    revs, tree: Path, head: str, source: _ReviewSource | None, edits
) -> Iterator[tuple[_ReviewSource | None, str]]:
    """Compute a review's diff and its path evidence from the one captured set of edits,
    whatever kind of reviewer reads it (a save between two live reads would otherwise make
    the recorded paths describe another file version than the prompt)."""
    if not revs:
        yield source, ""
        return
    source = replace(source or _ReviewSource(), head=head)
    if source.refusal is not None:
        yield source, ""
        return
    untracked = tuple(W.untracked_files(tree)) if source.worktree is not None else None
    timeout_s = max(r.timeout_s for r in revs)
    with _reviewer_snapshot(tree, head, edits, timeout_s) as (snapshot, error):
        yield replace(source, snapshot=snapshot, untracked=untracked), error


def _reviewed_tree(repo, cfg, st, it, called_from) -> dict[str, str]:
    """The identity of the item's tree when the round's source was taken. The record names it,
    not the tree held when the review ends, which may hold edits no reviewer saw."""
    wt = item_tree(repo, cfg, st, it, called_from)[0] if it is not None else None
    return {"reviewed_tree": GD.tree_identity(wt)} if wt is not None and wt.exists() else {}


def _snapshot_subject(it, source: _ReviewSource | None):
    if it is not None and source is not None and source.snapshot is not None:
        return replace(it, worktree=str(source.snapshot))
    return it


def _run_in_review_tree(reviewer, tree: Path, head: str, capture, run):
    if reviewer.kind != "command":
        return run(tree)
    edits, capture_error = capture
    if capture_error:
        return RV.ReviewResult(
            reviewer.name, reviewer.model, reviewer.resolved_family(), reason=capture_error
        )
    with _reviewer_snapshot(tree, head, edits, reviewer.timeout_s) as (snapshot, error):
        if snapshot is None:
            return RV.ReviewResult(
                reviewer.name, reviewer.model, reviewer.resolved_family(), reason=error
            )
        return run(snapshot)


#: Times a review takes the head and the edits of a tree that moves under it. While git writes the tree it
#: waits between them, in all at most as long as a command waits for a lock.
_TRIES = 5
_MOVING = (
    "the item's tree is being merged or committed to and moved each of the "
    f"{_TRIES} times the review read it: its files are not those of one commit. Finish that (a gate "
    "run may be syncing the base; `git status` in the tree names a merge left open), then run the "
    "review again"
)


def _scope_from_capture(repo, cfg, st, log, it, say, revs, sargs):
    """Select the round and produce its diff and evidence from one capture."""
    item, gate = sargs["item"], sargs["gate"]
    branch, commit = sargs["branch"], sargs["commit"]
    called_from = sargs["called_from"]
    # The head the diff is taken from, captured BEFORE the diff (B4f5be8179f): a commit
    # landing in between is then in the diff AND after this head, so it is reviewed again
    # by the next delta rather than counted as reviewed by none.
    source = None if commit else _review_source(repo, cfg, st, item, branch, called_from)
    taken = _head_of(repo, it, source.branch if source else branch, commit)
    # An explicit ref still uses the item's local submodule repositories when present.
    # _review_edits separately decides whether the chosen source includes working edits.
    item_tree = W.load_path(repo, it.worktree) if it is not None and it.worktree else None
    tree = item_tree if item_tree is not None and item_tree.is_dir() else repo
    review_edits, snapshot_error, snapshot = None, "", {}
    with ExitStack() as review_inputs:
        # The diff selector knows the effective round, including automatic deltas and fixes.
        def prepare_source(effective_delta: bool) -> _ReviewSource | None:
            nonlocal review_edits, snapshot_error, snapshot, taken
            use_delta = _captures_delta(it, gate, sargs["chunks"], sargs["base"], effective_delta)
            for _ in range(_TRIES):
                # before the files are taken: an edit in between then reads as not reviewed
                began = _reviewed_tree(repo, cfg, st, it, called_from)
                review_edits = _review_edits(revs, tree, taken, source, use_delta)
                frozen, snapshot_error = review_inputs.enter_context(
                    _frozen_review_source(revs, tree, taken, source, review_edits)
                )
                # Head and edits of one moment: a base synced in between would read as the item's own
                # edits (B-delta-review-races-base-sync).
                now = _head_of(repo, it, "", "") if review_edits is not None else taken
                busy = review_edits is not None and being_written(tree)
                if now == taken and not busy:
                    break
                taken = now
                pause(float(cfg.lease.acquire_timeout_s) / _TRIES if busy else 0)
            else:
                sargs["moving"] = _MOVING
            # Every round attests the frozen files its diff came from.
            snapshot = _reviewed_snapshot(repo, cfg, st, _snapshot_subject(it, frozen), called_from)
            snapshot.update(began)
            return frozen

        sargs["prepare_source"] = prepare_source
        scope = _scope(repo, cfg, st, log, it, say, revs, locals_=sargs)
    return scope, tree, taken, (review_edits, snapshot_error), snapshot


def _delta_kept(it, gate: str, kind: str) -> list | None:
    """The gate's earlier recorded findings a delta round merges into, so a delta round's
    output numbers its own findings by their place in that record (bug B32ce00713b).

    None for a full round or a chunk re-run: a full round replaces the record with its own
    findings (a multi-reviewer full round's verdict scope is named by `_say_triage_scope`),
    and a chunk re-run already folds the record into the result it prints.

    A delta with no earlier record numbers from an EMPTY list, not None: an empty input
    to ``_record_numbers`` still seeds the growing list, where None re-numbers each
    reviewer from #1 (a delta round with two reviewers printed the second's finding #1)."""
    if kind != "delta" or it is None:
        return None
    prior = _prior_evidence(it.gates.get(gate))
    kept = prior.get("chunk_findings")
    if isinstance(kept, list):
        return list(kept)
    return [] if kept is None else None


def _ready_reviewers(
    selected, st, gate: str, cfg, say, every=None
) -> tuple[list[RV.Reviewer], str]:
    """Give the gate its live pool and the remedy if it has no reviewers. ``every`` configured
    reviewer, to judge an explicit order by (None: a ``--chunk`` re-run, which follows no order)."""
    _say_selection(selected, say)
    why = "" if every is None else misnamed(every, selected.reviewers, gate, cfg, say)
    if not selected.reviewers:
        return [], (
            f"No reviewer is configured for gate {gate!r}. "
            + "".join(f"{n}. " for n in selected.notes)
            + "`ddflow reviewers detect --write` finds local models.\n"
            "Recording UNAVAILABLE — which is NOT a pass." + (f"\n{why}" if why else "")
        )
    if why:
        return [], why
    revs, shed = _shed_degraded(selected.reviewers, st, gate, cfg.review.degraded_cooldown_s, say)
    if not revs:
        return [], (
            f"Every reviewer for gate {gate!r} is degraded ("
            + ", ".join(shed)
            + ") and was shed. Recording UNAVAILABLE — which is NOT a pass. "
            + "`ddflow doctor` names the degraded reviewers."
        )
    return revs, ""


def _keep_for(keeps: dict, files, repo: Path, item: str, gate: str, name: str):
    """The reply file a whole-diff run of reviewer `name` keeps (None for a retry of
    chosen files), registered in `keeps`."""
    if files:
        return None
    keeps[name] = _ReplyFile(repo, item, gate, name)
    return keeps[name]


def _teller(transcript: list[str], on_progress: Callable[[str], None] | None):
    """A `say` that records each line in `transcript` and forwards it to `on_progress`."""

    def say(line: str) -> None:
        transcript.append(line)
        if on_progress:
            on_progress(line)

    return say


def _unreviewed(log, spent, replied, what, transcript, say, out: O.Outcome) -> O.Outcome:
    """``out`` of a round that ends here. When no reviewer came back with anything, no review ran, and what the round
    ``spent`` (`scope._review_force`: an approval and the use of it) is given back."""
    for ask_id, use in [] if any(replied) else spent:
        if CN.give_back(log, ask_id, use, why=f"{what}: no reviewer replied"):
            say(f"approval {ask_id} was not used up: no reviewer replied. Use it again.")
            out.data["text"] = "\n".join(transcript)
    return out


def _review_gate(  # noqa: PLR0913 -- what to diff is one of commit | branch | the item's tree, and called_from says where the caller stands
    repo: Path,
    *,
    gate: str = "critic",
    item: str = "",
    intent: str = "",
    context: str = "",
    base: str = "",
    on_progress: Callable[[str], None] | None = None,
    commit: str = "",
    branch: str = "",
    called_from: Path | None = None,
    agent: str = "",
    chunks: list[int] | list[str] | str | None = None,
    delta: bool = False,
    force: bool = False,
    reason: str = "",
    approval: str = "",
    full: bool = False,
    exclude: str = "",
    include_pinned: bool = False,
    extra_evidence: dict[str, Any] | None = None,
) -> O.Outcome:
    """Run every reviewer configured for `gate`, and record the outcome against `item`.

    A FULL round -- anything that can cover the item's whole diff -- and a `delta` (only
    what changed since the head the gate's last review covered, as is a `commit`/`base`
    at or after that head) both count against `[review].max_rounds` (decision
    D-gate-economy 2); a `--chunk` re-run and triage never do.
    `force` with a `reason` runs a round past the cap (a full one, or a delta with `delta`),
    recorded in the evidence.

    A plain review of a gate that already has a recorded review is a FULL re-review whose
    prompt carries the previous findings and their triage (`_with_previous_findings`,
    decision D-gate-economy 3); with `[review].delta_default` (off unless a project turns
    it on) it is a `delta` instead, and `full` forces a full round. A delta's findings are
    merged into the gate's record (`_merge_delta`).

    `chunks` re-reviews only those chunks (numbered as the recorded review printed
    them) and merges the result into that record -- see `_rerun_scope`.

    `commit` reviews that one landed commit instead of the item's branch -- the
    after-merge review, recorded against the item (done or not) all the same. `branch`
    reviews that branch against base, for an item claimed without a worktree (see
    `diff_for` for how the branch is otherwise found).
    """

    # Collected AND forwarded. The CLI prints each line as it happens so a two-minute
    # review does not look like a hang; the MCP tool has no live channel, so the same
    # lines become its body — which is what its PROSE_TOOLS entry has always promised
    # ("reviewer findings, already formatted with their severities"). One transcript, two
    # deliveries, rather than a second rendering of the same run.
    transcript: list[str] = []

    say = _teller(transcript, on_progress)

    log, cfg, st = _load(repo, agent)
    gates = GD.load_gates(repo, cfg)

    def unavailable(reason: str, **extra) -> O.Outcome:
        """Record it, then report it. An unrecorded UNAVAILABLE is indistinguishable
        from a gate nobody ran, which is how "we reviewed it" becomes true on paper."""
        evidence = extra.pop("evidence", None)
        if item:
            _record(
                repo,
                log,
                cfg,
                st,
                item,
                gate,
                "unavailable",
                called_from,
                gates,
                reason=reason,
                evidence=evidence,
            )
        return O.nothing(
            "review",
            reason,
            id=item,
            gate=gate,
            outcome="unavailable",
            findings=[],
            text=reason,
            **extra,
        )

    refused = _early_refusal((full, force, delta), log, cfg, st, item, gate, say, gates, repo)
    if refused is not None:
        return refused

    extra_evidence = _name_the_item(
        repo, cfg, st, item, gate, agent, say, extra_evidence, called_from
    )
    dispatch = RV.ReviewerDispatch()
    every = RV.load_reviewers(repo)
    selected = dispatch.select(every, gate, gates.get(gate))
    revs, no_reviewers = _ready_reviewers(selected, st, gate, cfg, say, None if chunks else every)
    author_model, _ = _author_model(st, agent, "", cfg)
    revs, no_reviewers = _drop_author_model(revs, author_model, cfg, say, no_reviewers)
    if no_reviewers:
        return unavailable(no_reviewers, how="", evidence=nobody_asked(gate, cfg, no_reviewers))

    it = st.items.get(item)
    revs = _order_cross_family_first(revs, author_model, cfg, say, gate=gate)
    sargs: dict[str, Any] = {
        "item": item,
        "gate": gate,
        "chunks": chunks,
        "delta": delta,
        "commit": commit,
        "base": base,
        "branch": branch,
        "called_from": called_from,
        "force": force,
        "reason": reason,
        "agent": agent,
        "approval": approval,
        "full": full,
        "spent": [],
    }
    whole = {**sargs, "repo": repo, "base": ""}
    two = second_for(cfg, it, gate, author_model, revs, every, lambda: _risky_files(cfg, st, whole))
    replied: list[bool] = []  # of each reviewer asked: did it say anything at all?
    what = f"{item}.{gate}"
    unreviewed = partial(_unreviewed, log, sargs["spent"], replied, what, transcript, say)
    scope, tree, taken, capture, snapshot = _scope_from_capture(
        repo, cfg, st, log, it, say, revs, sargs
    )
    kind, done, forced, diff, how, why, rerun = scope
    supers, fix = sargs.get("supers") or set(), bool(sargs.get("fix"))
    extra_evidence = round_evidence(extra_evidence, supers, fix, _delta_rounds(it, gate), say)
    extra_evidence = _cite_grant(extra_evidence, sargs.get("grant", ""))
    extra_evidence = _mark_partial_retry(extra_evidence, sargs)
    if why:
        return unreviewed(_why_outcome(log, cfg, it, gate, how, why, sargs))
    diff, extra_evidence, skipped = REX.apply(
        diff, cfg, repo, say, extra_evidence, it.tags if it else None, exclude, include_pinned
    )
    if not diff.strip():
        suffix, evidence = _empty_diff_report(kind)
        return unreviewed(
            unavailable(
                f"Empty diff ({how}) — nothing to review" + skipped.empty_note() + suffix,
                how=how,
                evidence=evidence,
            )
        )

    intent = intent or _item_intent(it)
    if not intent:
        return unreviewed(_intent_missing(item, gate, how))
    intent = LENS.asked(intent, gate, gates.get(gate), extra_evidence)

    revs, prior, only = _announce_rerun(rerun, revs, item, gate, say)
    delta_kept, followup = _delta_kept(it, gate, kind), is_followup(it, how)
    context = dispatch.pack(
        context,
        [
            lambda c: _with_previous_findings(
                c,
                log,
                it,
                item,
                gate,
                say,
                kind=kind,
                rerun=prior,
                supers=supers,
                fix=fix,
                floor=_floor_for(cfg, kind, fix),
            ),
            lambda c: with_earlier_work(c, repo, cfg, st, it, sargs, how, diff),
            lambda c: _with_guidance(c, cfg, st, item, gate, say),
            lambda c: skipped.with_pins(c, cfg),
        ],
    )

    keeps: dict[str, _ReplyFile] = {}
    overrides = P.overrides_from(cfg)
    tick_s = min(PROGRESS_EVERY_S, max(1, cfg.lease.heartbeat_s))
    keep_lease = _lease_ticker(log, cfg, it, tick_s)
    _log_started(log, it, item, gate)
    results = []
    say(_BACKGROUND_HINT)

    def one(r, files=None):
        sent = RT.files_diff(diff, files) if files else diff
        keep = _keep_for(keeps, files, repo, item, gate, r.name)
        say(f"→ {r.name} ({r.resolved_family()}) reviewing {len(sent)} chars from {how}")
        got = _run_in_review_tree(
            r,
            tree,
            taken,
            capture,
            lambda review_tree: RV.review(
                r,
                sent,
                intent,
                context=context,
                repo=repo,
                tree=review_tree,
                cfg=cfg,
                prompt_overrides=overrides,
                on_progress=say,
                on_tick=keep_lease,
                tick_s=tick_s,
                only=None if files else only,
                on_chunk=keep.add if item and keep else None,
                on_plan=keep.plan if item and keep else None,
                manifest=RM.for_review(diff, skipped, cfg, followup=followup),
                chunk_max_tokens=cfg.review.chunk_max_tokens,
                split_rounds=cfg.review.split_rounds,
                retry_min_answered=cfg.review.retry_min_answered,
                source=partial(_as_reviewed, repo, snapshot),
            ),
        )
        # before `own_answer`: a reply another gate has already is a reply, and it was paid for
        # taken out: `transport.note_answer` is for this question alone, no part of the record
        replied.append(bool(got.origin.pop("answers", None)))
        return LENS.own_answer(got, it, gate, say)

    extra_evidence = extra_evidence if extra_evidence is not None else {}

    def retry_lost(r, files):
        second = one(r, files)
        _note_degraded(second, r, gate, cfg.review.degraded_cooldown_s, extra_evidence, say)
        return second

    enough = _round_stop(cfg, author_model, revs, say, extra_evidence)
    for r, res in _run_reviewers(
        revs,
        gate,
        cfg,
        repo,
        one,
        say,
        extra_evidence,
        rerun=bool(prior),
        retry=retry_lost,
        prefer=two.prefer,
    ):
        refused = _rerun_refusal(prior, res, item, gate)
        if refused is not None:
            return refused
        results.append(res)
        _say_result(say, res, delta_kept)
        _note_degraded(res, r, gate, cfg.review.degraded_cooldown_s, extra_evidence, say)
        if enough(res, _without_author_model(results, author_model, cfg)):
            break

    results = _without_author_model(results, author_model, cfg)
    if not results:
        why = extra_evidence.get("failover", {}).get("reason") or f"No reviewer ran for {gate!r}."
        return unreviewed(unavailable(why, how=how, evidence=extra_evidence))

    two.note(results, extra_evidence, say)
    identifying = _identifying_reviewer(results, author_model, cfg)
    outcome, extra_evidence = _gate_outcome(
        identifying,
        results,
        it,
        item,
        gate,
        _converges(kind, fix),
        cfg,
        extra_evidence,
        say,
        author_model=author_model,
        kind=kind,
    )
    named = _failing_reviewer(
        results, it, gate, _converges(kind, fix), cfg, identifying, author_model
    )
    if item:
        extra_evidence = {
            **(extra_evidence or {}),
            **_tier_evidence(st, cfg, agent, identifying, results),
        }
        outcome = _record_review(
            repo, log, cfg, st, it, item, gate, outcome,
            called_from=called_from, gates=gates, say=say, best=identifying, named=named, results=results, keeps=keeps, extra_evidence=extra_evidence,
            scope=(taken, kind, done, forced, how, len(diff), snapshot),
        )  # fmt: skip

    data: dict[str, Any] = {
        "id": item,
        "gate": gate,
        "outcome": outcome,
        "how": how,
        "reviewer": named.reviewer,
        "family": named.family,
        "findings": _finding_rows(results),
        "text": "\n".join(transcript),
    }
    return unreviewed(_answer_outcome(identifying, data, named=named))


def _as_reviewed(repo: Path, snapshot: dict[str, Any], path: str) -> bytes | None:
    """The bytes of ``path`` in the version this round reviews: the blob its record names for it.
    None when git does not hold it, as for a file with uncommitted edits."""
    entry = str((snapshot.get(REVIEWED_PATHS_FIELD) or {}).get(path) or "").split()
    got = W.git(repo, "cat-file", "blob", entry[-1], binary=True) if len(entry) > 1 else None
    return got.out_bytes if got is not None and got.ok else None


def _rerun_refusal(prior, res, item: str, gate: str):
    """The refusal for a re-run result, or None. An ERROR, or a cut that does not match, is
    refused WITHOUT recording: the record holds every other chunk's coverage, and a later
    --chunk needs it."""
    if not prior:
        return None
    why = (
        (res.reason or "the re-run errored")
        if res.status == RV.ERROR
        else RV.merge_rerun(prior, res)
    )
    if not why:
        return None
    return O.Outcome(kind="review", data={"id": item, "gate": gate}, exit=O.REFUSED, reason=why)


def _answer_outcome(identifying, data: dict[str, Any], named=None):
    """The MCP/CLI answer for a gate's identifying run: OK on REVIEWED, refused with the
    failing reviewer's status otherwise. Extracted from `_review_gate` so its branch count
    stays under the complexity ratchet."""
    exit_code = {
        RV.REVIEWED: O.OK,
        RV.PARTIAL: O.REFUSED,
        RV.UNAVAILABLE: O.NOTHING,
        RV.ERROR: O.FAIL,
    }[identifying.status]
    if exit_code == O.OK:
        return O.ok("review", **data)
    return O.Outcome(
        kind="review",
        data=data,
        exit=exit_code,
        reason=(named or identifying).reason
        or f"{len((named or identifying).findings)} finding(s)",
    )
