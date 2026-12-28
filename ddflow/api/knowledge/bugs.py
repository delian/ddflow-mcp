"""Filing a bug and the fix task that carries it through the queue."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import ddflow.api._dedupe as DD

from ...core import globspec as GS
from ...core import ids as IDS
from ...core import outcome as O
from ...services import reprobundle as RB
from ...services.asked import Asked
from ...services.logview import screened_transaction, transaction_state, used_now
from .._base import _load
from .bug_list import (  # noqa: F401
    BUG_SEVERITIES,
    SEVERITY_RANK,
    bug_search,
    bug_status,
    finish_bug_list,
    severity_rank,
)
from .bug_tags import found_tags
from .bug_tasks import (  # noqa: F401 -- compatibility re-exports
    _ask_found_scope,
    _file_fix_task,
    _fix_task_id,
    _live,
    bug_file_tasks,
    missing_loud,
)

BUG_SCOPES = ("project", "ddflow")
#: The command line (with `{id}`) that prepares an upstream report, once there is one ("" until).
#: The offer to prepare a report names it, so it is only made when this is set
#: (tests/test_bug_scope.py pins it to the parser).
BUG_REPORT_COMMAND = ""


def upstream_offer(scope: str, bid: str) -> str:
    """One line offering an upstream report for a ddflow-scoped bug; '' when the bug is
    the project's own or the command that prepares the report is not there yet."""
    if scope != "ddflow" or not BUG_REPORT_COMMAND:
        return ""
    return (
        f"This bug is in ddflow itself: `{BUG_REPORT_COMMAND.format(id=bid)}` "
        "prepares an upstream report."
    )


def bug_found(  # noqa: PLR0913 -- BACKLOG B179: a BugDraft record, as task_add's TaskDraft
    repo: Path,
    *,
    summary: str,
    item: str = "",
    id: str = "",
    title: str = "",
    severity: str = "",
    scope: str = "",
    globs: str = "",
    no_task: bool = False,
    answer: DD.Answer | None = None,
    agent: str = "",
    test: str = "",
    repro_cmd: str = "",
    repro_capture: str = "",
    evidence: str = "",
    tags: str | list[str] = "",
    test_ids: list[str] | None = None,
    test_base: str = "",
    suite_run: dict[str, str] | None = None,
) -> O.Outcome:
    """File a bug. ``test_ids`` and ``test_base`` (a baseline-red filing: the failing ids and
    the branch they fail on) are written as fields of the event,
    so readers take them from there and parse the summary only for a bug filed before the
    field existed (B1e7a0c907f). ``suite_run`` {sha, run} is the whole-suite run that saw them
    fail (the deferred run's filings). One that reads like an existing record is refused until ``answer``
    says what it is; a bug a task will fix is filed against it (``item``), which answers
    that candidate. ``answer`` extending an OPEN bug appends to it and files nothing.
    ``title``, ``severity`` (low|medium|high|critical) and ``scope`` (``project``, or
    ``ddflow`` for a bug in ddflow itself) are optional event fields.

    A bug is an item in the queue (B-bugs-as-items): unless ``no_task`` (a bug fixed in
    the commit that found it) or ``[bugs].file_task`` is off, the same transaction files
    its fix task -- `_file_fix_task` -- and the reply carries ``fix_task``. ``globs`` are
    the fix task's files, kept verbatim; absent, the bug's own found scope when its text
    names at most `[bugs].named_scope_at` files, else the item's filtered by inherit_globs (naming
    other files keeps only their source globs) that exist in the tree
    (a ddflow-scoped bug never takes the found scope: `--globs` names its files). An OPEN bug-fix task named as ``item`` (one fixing no other bug) is
    the fix itself and nothing new is filed."""
    scope = (scope or "").strip().lower()
    severity = (severity or "").strip().lower()
    title = " ".join((title or "").split())
    summary = " ".join(summary.split())
    bad = _bug_fields_problem(summary, scope, severity, globs) or RB.mode_problem(repro_capture)
    if bad:
        return O.failed("bug.found", bad)
    tag_list, bad_tags = found_tags(tags)
    if bad_tags:
        return O.failed("bug.found", bad_tags)
    log, cfg, st = _load(repo, agent)
    minted = IDS.mint(cfg, st, "bug", events=log.read_all, given=id, hash_parts=(summary, item))
    bid = minted.id
    chk = DD.check_add(
        repo,
        log,
        cfg,
        st,
        DD.Record(
            kind="bug", event_kind="bug.found", rid=bid, title=title, body=summary, item=item
        ),
        answer,
    )
    if chk.refusal is not None:
        return chk.refusal
    # Only what was said is written, so a plain re-report of a ddflow-scoped bug (same
    # id) does not turn it back to `project`; `--scope project` says it and does.
    said = (("title", title), ("severity", severity), ("scope", scope), ("tags", tag_list))
    extra = {k: v for k, v in said if v}
    if globs:
        extra["globs"] = GS.parse(globs)
    if evidence:
        extra["found_evidence"] = evidence
    if test_ids:
        extra["test_ids"] = [str(t) for t in test_ids]
    if test_base:
        extra["test_base"] = test_base
    if suite_run:
        extra["suite_run"] = dict(suite_run)
    if chk.extension:
        # The text goes onto the OPEN bug it was answered onto; what was said about its
        # title, severity or scope goes with it (a merge: an empty field never blanks one).
        target = chk.extension["target"]
        held = st.bugs.get(target)  # the target may be another kind of record
        with transaction_state(log):
            if extra and held is not None:
                log.append("bug.found", target, dict(extra))
            out = DD.extend(log, cfg, chk, "bug.found")
        offer = upstream_offer(scope or (held.scope if held else "project"), target)
        return O.ok("bug.found", **{**out.data, **({"offer": offer} if offer else {})})
    unstored: list[
        tuple[str, bytes]
    ] = []  # stored once the lock is held: a busy filing leaves none
    repro = RB.attach(
        repo, cfg, st, log, bid, item=item, agent=agent, test=test, repro_cmd=repro_cmd,
        capture=repro_capture, pending=unstored,
    )  # fmt: skip
    prior = st.bugs.get(bid)
    # The bug's own event names its fix task, and is written FIRST: the lock is no
    # rollback (each append is durable on its own), so the order decides what a crash
    # between the two leaves behind. A bug naming a task not yet filed is repaired by
    # `bug file-tasks`, which walks open bugs whose task is missing as well as those with
    # none, and by a re-report of the same id, which files the task the record names and
    # has not got; a task for a bug that was never recorded would be repaired by nothing.
    # Any other re-report (`prior`) files nothing: the record already has what it has.
    # What the reply then SAYS about the task -- claim it now, it is queued, ask -- is the
    # `[bugs].on_found` knob's business (B-bugs-fix-now), decided from `fix_task` here.
    fix: dict[str, Any] = {"fix_task": "", "filed": False}

    def screen(now) -> Asked:
        return _ask_found_scope(
            log, cfg, now, bid, no_task=no_task, summary=summary, item=item,
            globs=globs, scope=scope,
        )  # fmt: skip

    def moved(event, _asked: Asked) -> bool:
        return event.subject in (item, bid)

    with screened_transaction(log, screen, moved) as (st, asked):
        RB.stored_later(repo, unstored, repro)
        # Decided from the log as it is NOW, under the lock: a task another process filed
        # (or claimed) since `_load` must be seen, or it is filed twice -- a second
        # definition of a live id, over its holder.
        prior = st.bugs.get(bid)
        dangling = prior is not None and prior.open and bool(prior.fix_task)
        dangling = dangling and not _live(st, prior.fix_task)  # type: ignore[union-attr]
        filing = cfg.bugs.file_task and not no_task and (prior is None or dangling)
        fix_id = _fix_task_id(st, cfg, bid, item) if filing else ""
        linked = {"fix_task": fix_id} if fix_id else {}
        minted = IDS.confirm(cfg, "bug", minted, used=used_now(log), hash_parts=(summary, item))
        log.append(
            "bug.found",
            bid,
            {
                "item": item,
                "summary": summary,
                **extra,
                **linked,
                **repro,
                **IDS.key_field(minted),
                **chk.fields,
            },
        )
        DD.after_add(log, cfg, bid, chk)
        if filing:
            fix = _file_fix_task(
                log, cfg, st, bid, title=title, summary=summary, item=item, globs=globs,
                scope=scope or (prior.scope if prior else "project"), asked=asked,
            )  # fmt: skip
    # A re-report merges into the record and never reopens it (see `_h_bug_found`). Said
    # out loud, because otherwise a real recurrence filed under an id already closed
    # vanishes without a word. Only an EXPLICIT `--id` can land on a closed record: an
    # auto id is time-salted (core/ids.py), so the same text without an id is a new id,
    # and the duplicate check above is what catches it.
    offer = upstream_offer(scope or (prior.scope if prior else "project"), bid)
    more: dict[str, Any] = {"offer": offer} if offer else {}
    more["fix_task"] = fix["fix_task"] or (prior.fix_task if prior else "")
    more["fix_task_filed"] = fix["filed"]
    more["glob_warnings"] = fix.get("glob_warnings", [])
    more["repro"] = repro.get("repro", {})
    if prior is not None and prior.resolution:
        return O.ok("bug.found", id=bid, resolution=prior.resolution, **more, **chk.data())
    return O.ok("bug.found", id=bid, **more, **chk.data())


def _bug_fields_problem(summary: str, scope: str, severity: str, globs: str) -> str:
    """Why `bug found`'s fields cannot be recorded, or ""."""
    if not summary:
        return "a bug needs a summary: pass one line saying what is wrong"
    if scope and scope not in BUG_SCOPES:
        return f"unknown scope {scope!r}: one of {', '.join(BUG_SCOPES)}"
    if severity and severity not in BUG_SEVERITIES:
        return f"unknown severity {severity!r}: one of {', '.join(BUG_SEVERITIES)}"
    return GS.problem(GS.parse(globs))


def _unknown_bug(kind: str, bid: str, st) -> O.Outcome:
    """The refusal for an id that names no recorded bug, shared by every closure.

    An unknown id used to be closed anyway, folding a phantom bug while the real one
    stayed open -- typically the TASK id, passed because `bug found --item` links one.
    """
    linked = sorted(b.id for b in st.bugs.values() if b.item == bid and b.open)
    hint = (
        f" Open bugs linked to {bid}: {', '.join(linked)} -- close those ids."
        if linked
        else " `ddflow recall` or `ddflow status` lists the open bugs."
    )
    return O.refused(kind, f"no bug {bid} is recorded in this log.{hint}", id=bid)
