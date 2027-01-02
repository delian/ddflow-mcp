"""Fix-task creation and binding for bugs."""

from __future__ import annotations

import difflib
from pathlib import Path
from posixpath import normpath
from typing import Any

from ...adapters import git as GIT
from ...core import ids as IDS
from ...core import outcome as O
from ...core.defaults import DEFAULT_PRIORITY
from ...core.flow import FEATURE, branch_kind
from ...core.model import ABANDONED, DONE, Item
from ...services.asked import Asked, ask
from ...services.bug_globs import fix_task_globs, inherited_glob_warning
from ...services.completion import fixes_of
from ...services.items import TaskDraft, add_task
from ...services.logview import screened_transaction
from .._base import _load

#: A fix task's title is the bug's headline behind "Fix bug X:" -- the words `show <bug>`
#: already recognises as a fix's own claim (`api.reporting._show_bug`). Cut, not wrapped:
#: the whole summary is in the body.
_FIX_TITLE_MAX = 120


#: What every fix task says a bug fix owes, in the operator's approved words
#: (QA-bugfix-brief-three-requirements). Change it only with the operator's approval.
FIX_REQUIREMENTS = (
    "A bug fix owes three things:\n"
    "1. Build the first regression test from the bug's own recorded example (its summary, "
    "evidence and repro), and watch it FAIL on the unfixed code.\n"
    "2. Add a test that inputs which worked before still work. Collect them from the project's "
    "tests, docs and records, not from memory.\n"
    "3. If the fix refuses or changes anything that used to be accepted, say what, in the "
    "`implement` gate's evidence and in your final message. If it changes nothing else, say so "
    "there."
)


def _fix_task_of(st, cfg, item: str, bug_id: str):
    """The OPEN bug-fix task ``item`` names as the fix of ``bug_id``, or None. A report filed
    against the task that is fixing it (`bug found --item <fix task>`, the dedupe's
    `filed_against`) names its fix; one filed against the item it was FOUND in -- a feature,
    a finished task, a phase, or the fix task of ANOTHER bug (B8fb4a2ec4a) -- names where to
    look, and gets a task of its own."""

    it = st.items.get(item) if item else None
    if it is None or it.removed or not it.is_work or it.terminal:
        return None
    if it.fixes and bug_id not in it.fixes:
        return None
    return it if branch_kind(it, cfg) != FEATURE else None


def _open_phase_of(st, item: str) -> str:
    """The nearest OPEN phase at or above ``item``, or "". A finished phase does not take
    new work (a task filed under it would sit open beneath a phase that says done), and
    a phase with ``needs`` of its own does not either: a bug fix task is a `no-deps`
    leaf, and sitting beneath a phase whose needs it inherits would hold it behind
    unrelated phases (B53cff7c735). Both fall back to the standing bugs phase."""

    it = st.items.get(item) if item else None
    if it is None or it.removed:
        return ""
    for node in (it, *st.ancestors(item)):
        if node.kind == "phase" and not node.terminal and not node.removed and not node.needs:
            return node.id
    return ""


def _own_fix_id(st, cfg, bug_id: str) -> str:
    """The bug's own fix task id (`[ids].fix_task`, `fix-<bug>` by default): one obvious
    name per bug, so a second report finds the task already there instead of filing a
    twin -- or, when that one was ABANDONED, which nothing revives, the first
    `[ids].fix_task_followup` (`fix-<bug>-2`, `-3`, ...) that is not abandoned too
    (B974e34fa83). Decided from the fold the caller holds inside its transaction, so the
    id is free when it is filed (L-free-id-before-add)."""

    used = IDS.taken(st)
    # seq=1: the bug's OWN fix task is one fixed name (a `{seq}` in its template is the
    # first number), so a second report finds it instead of minting the next number
    tid = IDS.render(cfg, "fix_task", used=used, parent=bug_id, seq=1)
    n = 1
    while (it := st.items.get(tid)) is not None and not it.removed and it.state == ABANDONED:
        n += 1
        tid = IDS.render(cfg, "fix_task_followup", used=used, parent=bug_id, seq=n)
    return tid


def _fix_task_id(st, cfg, bug_id: str, item: str) -> str:
    """The id `_file_fix_task` will bind ``bug_id`` to: the open bug-fix task ``item``
    names, else its own fix task (`_own_fix_id`, whether or not it is already in the
    queue). One rule, so the bug event written before the task names the task that then
    gets filed."""
    named = _fix_task_of(st, cfg, item, bug_id)
    return named.id if named is not None else _own_fix_id(st, cfg, bug_id)


def _has_fix_task(st, cfg, bug_id: str, item: str) -> bool:
    """Whether ``bug_id`` already has its fix in the queue, so `_file_fix_task` would file
    nothing: the open bug-fix task ``item`` names, or its own fix task, not abandoned."""
    if _fix_task_of(st, cfg, item, bug_id) is not None:
        return True
    have = st.items.get(_own_fix_id(st, cfg, bug_id))
    return have is not None and not have.removed


def _bugs_parent(log, cfg, st) -> tuple[str, str]:
    """``(parent, phase_made)``: the open standing bugs phase for a fix task, made when
    absent. Once the standing phase is done (nothing reopens a phase) the follow-ups
    `<phase>-2`, `-3`, ... are tried in turn: the first open one is reused, the first
    absent one is made. By id convention only."""
    phase_made = ""
    parent = ""
    n = 1
    while not parent:  # the standing phase, else its follow-ups (`bugs-2`, ...) once it is done
        pid = cfg.bugs.phase if n == 1 else f"{cfg.bugs.phase}-{n}"
        standing = st.items.get(pid)
        if standing is None or (standing.removed and n == 1):
            phase_made = pid
            log.append(
                "phase.added",
                phase_made,
                {
                    "title": "Bugs",
                    "needs": [],
                    "globs": [],
                    "body": "Fix tasks for bugs filed by `bug found`.",
                    "tags": [],
                    "priority": DEFAULT_PRIORITY,
                    "line": "",
                },
            )
            st.items[phase_made] = Item(id=phase_made, kind="phase", title="Bugs")
            parent = phase_made
        else:
            parent = _open_phase_of(st, pid) if standing.kind == "phase" else ""
        n += 1
    return parent, phase_made


def missing_loud(root: Path, globs: list[str]) -> list[str]:
    """One warning per literal glob that names no TRACKED file (Bf839186cee): a fix task filed
    with such a glob holds a lease on a path nobody writes, while the file the reporter
    really means stays unprotected, and `bug found` used to let the wrong scope stand
    silently. A TRACKED file is the scope however the worktree stands, and a wildcard
    pattern is not a warning (a new file behind it cannot be told from a typo). Whether the
    path happens to exist on disk is not the test: a stray untracked file is a wrong scope
    too, and a tracked file deleted from the worktree is still its path. Loud, never a
    refusal: an explicit scope may still name a file the fix creates."""
    tracked: list[str] = GIT.files(root, "tracked") or []
    root_posix = root.resolve().as_posix().rstrip("/")
    out: list[str] = []
    for raw in dict.fromkeys(globs):
        if not raw or any(c in raw for c in "*?["):
            continue  # a pattern: a new file behind it cannot be told from a typo
        rel = normpath(raw)
        if rel.startswith(root_posix + "/"):
            rel = rel[len(root_posix) + 1 :]  # a host-absolute path inside the repo
        elif rel.startswith("/"):
            rel = rel.lstrip("/")  # a leading slash anchors to the repo root (`existing_globs`)
        if rel in tracked:
            continue  # a tracked file IS the scope, however the path is spelled
        near = difflib.get_close_matches(rel, tracked, n=3, cutoff=0.6)
        hint = f"; nearest: {', '.join(near)}" if near else ""
        out.append(f"{raw!r} names no tracked file{hint}")
    return out


def _fix_scope(
    log, cfg, st, asked: Asked, *, summary: str, item: str, globs: str, scope: str
) -> tuple[list[str], list[str], list[str]]:
    """(kept globs, dropped globs, warnings) of a fix task: `fix_task_globs` and
    `missing_loud`, which list the tree with git."""
    src = st.items.get(item) if item else None
    source = list(src.globs) if src else []
    named_at = cfg.bugs.named_scope_at

    def probe():
        kept, dropped = fix_task_globs(
            log.root,
            globs,
            source,
            summary,
            tool_bug=scope == "ddflow",
            named_scope_at=named_at,
        )
        return kept, dropped, missing_loud(log.root, kept) if globs else []

    # `globs` is a comma list or a list: its text is the key either way
    key = ("scope", str(globs), tuple(source), summary, scope == "ddflow", named_at)
    return ask(asked, key, probe)


def _ask_found_scope(
    log, cfg, st, bug_id: str, *, no_task: bool, summary: str, item: str, globs: str, scope: str
) -> Asked:
    """`bug found`'s fix task scope, asked before the lock; nothing when it files no task."""
    asked: Asked = {}
    if cfg.bugs.file_task and not no_task:
        held = st.bugs.get(bug_id)
        scope = scope or (held.scope if held else "project")
        _fix_scope(log, cfg, st, asked, summary=summary, item=item, globs=globs, scope=scope)
    return asked


def _ask_bulk_scopes(log, cfg, st, bug_id: str) -> Asked:
    """`bug file-tasks`' fix task scopes, asked before the lock."""
    asked: Asked = {}
    for b in _bugs_without_task(st, cfg, bug_id):
        _fix_scope(
            log, cfg, st, asked, summary=b.summary, item=b.item,
            globs=",".join(b.globs), scope=b.scope,
        )  # fmt: skip
    return asked


def _file_fix_task(
    log,
    cfg,
    st,
    bug_id: str,
    *,
    title: str,
    summary: str,
    item: str,
    globs: str,
    scope: str = "",
    asked: Asked | None = None,
) -> dict[str, Any]:
    """File the task that fixes ``bug_id`` and return ``{fix_task, filed, phase_made}``.

    The task: `fix-<bug>`, tagged a bug fix (the first of `[flow] bugfix_tags`, so
    `bugs_first` and gitflow both see it) and `no-deps` (no needs of its own, so none is a
    decision and not an omission, r-task-phase-needs-wave), under the item's own OPEN phase
    -- the nearest open phase at or above the found item, which the fix blocks (Be8ca1270a5,
    r-task-phase-needs-wave) -- else (a stray bug, a removed source, a finished phase) the
    standing `[bugs] phase` (made on first use; once it is done, its follow-up `<phase>-2`,
    `-3`, ... -- the first open or absent one, by id convention only) -- carrying ``globs``
    (verbatim) or the bug's
    own found scope (the files its text
    names plus the tests pinning them; past `[bugs].named_scope_at` named files, the item's
    that exist in the tree; a ddflow-scoped bug never takes the found scope), the item's
    priority and release line, and `fixes = [bug]`. Appends inside the caller's
    transaction; ``st`` is updated in place so a loop (`bug_file_tasks`) sees what it made.
    ``filed`` is False when the bug already has its fix: the open bug-fix task ``item``
    names, or a `fix-<bug>` already in the queue.

    ``asked`` holds the scope `_fix_scope` worked out before the caller took the lock.
    """

    tid = _fix_task_id(st, cfg, bug_id, item)
    if _has_fix_task(st, cfg, bug_id, item):
        return {"fix_task": tid, "filed": False, "phase_made": "", "glob_warnings": []}
    # A removed source still lends its files, priority and line: the bug is in those files
    # whether or not the item that touched them is still in the queue, and the fix task's
    # globs are what makes a feature on them wait. The parent is the item's own OPEN phase
    # (`_open_phase_of`): a bug found while working an item blocks that item's phase, so its
    # fix belongs there (r-task-phase-needs-wave), and `carry no hold` keeps it from stalling
    # the phase (D-old-work-behind-core-docs-accepted). A finished phase, a removed source or
    # a stray bug (no `--item`) has no such phase and falls back to the standing bugs phase.
    src = st.items.get(item) if item else None
    parent = _open_phase_of(st, item) if item else ""
    phase_made = ""
    if not parent:
        parent, phase_made = _bugs_parent(log, cfg, st)
    tags = list(cfg.flow.bugfix_tags)
    tag = "bugfix" if "bugfix" in tags else (tags[0] if tags else "bugfix")
    first = summary.strip().splitlines()[0] if summary.strip() else ""
    headline = " ".join((title or first).split())
    full_title = f"Fix bug {bug_id}: {headline}" if headline else f"Fix bug {bug_id}"
    if len(full_title) > _FIX_TITLE_MAX:
        full_title = full_title[: _FIX_TITLE_MAX - 3].rstrip() + "..."
    where = f" Found on {item}." if item else ""
    body = (
        f"Fixes bug {bug_id}: {summary.strip()}{where}\n\n"
        f"{FIX_REQUIREMENTS}\n\nThen "
        f"`ddflow complete {tid} --regression-test <test>` closes the bug with the task, but "
        f"only once the test fails on the unfixed code and passes on the fix. Run "
        f"`ddflow bug fixed {bug_id} --regression-test <test>` only after the fix has "
        f"landed on the base: a runnable check refuses an unlanded fix, while a check that "
        f"could not run (a collection error) is recorded could-not-run and still closes the "
        f"bug, which is not a pass. A fix that reached the base by another commit needs "
        f"`ddflow bug fixed {bug_id} --regression-test <test> --landed <sha>`, which checks "
        f"the test before and after that commit."
    )
    kept, dropped, missing = _fix_scope(
        log, cfg, st, {} if asked is None else asked,
        summary=summary, item=item, globs=globs, scope=scope,
    )  # fmt: skip
    kept, warnings = list(kept), list(missing)
    warnings += inherited_glob_warning(item, src.globs if src else [], kept, explicit=bool(globs))
    if dropped:
        body += f"\n\nNot attached, they match nothing in the tree: {', '.join(dropped)}."
    draft = TaskDraft(
        tid,
        parent=parent,
        title=full_title,
        needs=[],
        globs=kept,
        body=body,
        tags=[tag, "no-deps"],
        # the item's own priority when it set one; the bug band when it sits at the generic default
        priority=src.priority
        if src and src.priority != DEFAULT_PRIORITY
        else cfg.schedule.bug_priority,
        line=src.line if src else "",
        extra={"fixes": [bug_id]},
    )
    # readd: a REMOVED `fix-<bug>` comes back with the new definition, as it always did
    added = add_task(
        log, st, cfg, draft, dedupe="the fix task of a bug that was itself just checked", readd=True
    )
    if not added.ok:  # the globs were checked by the caller; an id has no colon
        raise ValueError(added.problem)
    return {"fix_task": tid, "filed": True, "phase_made": phase_made, "glob_warnings": warnings}


def _live(st, item: str) -> bool:
    """Whether ``item`` names an item in the queue (recorded and not removed)."""
    it = st.items.get(item) if item else None
    return it is not None and not it.removed


def _needs_fix_task(st, b, cfg=None) -> bool:
    """Whether open bug ``b`` has no fix task that will ever fix it: none in the queue; a
    DONE task it was merely reported against -- `bug found --item <open fix task>` links
    a report to that task, and the task's completion does not fix it (B8dcbf2f8da); an
    ABANDONED task, which nothing sends back -- its own `fix-<bug>` included, refiled as
    `fix-<bug>-2` (`_own_fix_id`, B974e34fa83); or a task in any other live state
    (OPEN, RUNNING, BLOCKED, REVIEW) whose `fixes` name a DIFFERENT bug -- the old
    `bug found --item <another bug's fix task>` bound a report to it whatever it was
    filed to fix (Bb141cbd8d8, which `bug found` no longer binds).
    Left alone: a done task's OWN bug (`verify --reopen` sends that task back), an open
    task with no `fixes` of its own (a hand-filed bug-fix task named as the fix,
    `_fix_task_of`, B8fb4a2ec4a), and a task whose `fixes` name this very bug
    (`--same-fix`)."""
    if not _live(st, b.fix_task):
        return True
    state = st.items[b.fix_task].state
    if state == ABANDONED:
        return True
    if state == DONE:
        return b.id not in fixes_of(st, b.fix_task, cfg)
    fix = fixes_of(st, b.fix_task, cfg)
    return bool(fix) and b.id not in fix


def _link(st, task: str) -> dict[str, str]:
    """The task a bug was linked to, with its state (open, running, done, ...); "missing"
    should it not be in the queue, which a link is only made to when it is."""
    it = st.items.get(task)
    return {"task": task, "state": it.state if it is not None and not it.removed else "missing"}


def _bind_existing_fix_task(log, st, b, task_id: str, cfg, *, dry_run: bool) -> O.Outcome:
    """Bind one bug to an existing task and append both sides of the fix link."""
    it = st.items.get(task_id)
    if it is None or it.removed or not it.is_work or it.terminal:
        return O.failed(
            "bug.file_tasks",
            f"{task_id!r} is not an open task that can fix {b.id}",
            id=b.id,
            task=task_id,
        )
    if b.fix_task and b.fix_task != task_id and not _needs_fix_task(st, b, cfg):
        return O.refused(
            "bug.file_tasks",
            f"bug {b.id} already has fix task {b.fix_task}",
            id=b.id,
            task=task_id,
        )
    if dry_run:
        return O.ok(
            "bug.file_tasks",
            filed=[],
            linked=[b.id],
            tasks={},
            links={b.id: _link(st, task_id)},
            dry_run=True,
            preview=False,
        )
    fixes = list(it.fixes)
    if b.id not in fixes:
        fixes.append(b.id)
        log.append("task.updated", task_id, {"fixes": fixes})
    log.append("bug.found", b.id, {"fix_task": task_id})
    return O.ok(
        "bug.file_tasks",
        filed=[],
        linked=[b.id],
        tasks={},
        links={b.id: _link(st, task_id)},
        dry_run=False,
        preview=False,
    )


def _bugs_without_task(st, cfg, bug_id: str) -> list:
    """The open bugs (``bug_id``, or all) that need a fix task, oldest first."""
    return sorted(
        (
            b
            for b in st.bugs.values()
            if b.open and (not bug_id or b.id == bug_id) and _needs_fix_task(st, b, cfg)
        ),
        key=lambda b: (b.found_at, b.id),
    )


def _file_missing_tasks(
    log, cfg, st, bug_id: str, dry_run: bool, asked: Asked | None = None
) -> dict[str, Any]:
    """File or preview the automatic tasks selected by one bug id or all open bugs."""
    filed: list[str] = []
    linked: list[str] = []
    tasks: dict[str, str] = {}
    links: dict[str, dict[str, str]] = {}
    for b in _bugs_without_task(st, cfg, bug_id):
        if dry_run:
            # The same test the write path applies, so the prediction is the outcome.
            if _has_fix_task(st, cfg, b.id, b.item):
                linked.append(b.id)
                links[b.id] = _link(st, _fix_task_id(st, cfg, b.id, b.item))
            else:
                filed.append(b.id)
                tasks[b.id] = _fix_task_id(st, cfg, b.id, b.item)
            continue
        fix = _file_fix_task(
            log,
            cfg,
            st,
            b.id,
            title=b.title,
            summary=b.summary,
            item=b.item,
            globs=",".join(b.globs),
            scope=b.scope,
            asked=asked,
        )
        # A partial `bug.found` carries the link: the fold merges and never blanks
        # (`_h_bug_found`), and an older ddflow folds it as the record it already has.
        log.append("bug.found", b.id, {"fix_task": fix["fix_task"]})
        (filed if fix["filed"] else linked).append(b.id)
        if not fix["filed"]:
            links[b.id] = _link(st, fix["fix_task"])
        if fix["filed"]:
            # The id filed, not `fix-<bug>` assumed: an abandoned one gets a successor.
            tasks[b.id] = fix["fix_task"]
    return {"filed": filed, "linked": linked, "tasks": tasks, "links": links}


def _file_tasks_outcome(result: dict[str, Any], bug_id: str, dry_run: bool, preview: bool):
    """Nothing-to-do and success share the same declared result fields."""
    if not result["filed"] and not result["linked"]:
        return O.nothing(
            "bug.file_tasks",
            f"{bug_id} already has a fix task"
            if bug_id
            else "every open bug already has a fix task",
            **result,
            dry_run=dry_run,
            preview=preview,
        )
    return O.ok("bug.file_tasks", **result, dry_run=dry_run, preview=preview)


def bug_file_tasks(
    repo: Path,
    *,
    bug_id: str = "",
    every: bool = False,
    dry_run: bool = False,
    task_id: str = "",
    agent: str = "",
) -> O.Outcome:
    """Give every OPEN bug that has no fix task one -- the one-shot upgrade for a log
    written before `bug found` filed them, and the repair for a bug whose `fix_task` names
    an item that is not in the queue (a crash between the two appends of `bug found`) or a
    finished task it was only reported against (`_needs_fix_task`, B8dcbf2f8da). A
    bug whose item is an open bug-fix task is linked to it (``linked``); any other gets
    `fix-<bug>` filed (``filed``), as `bug found` would have. Nothing to do is exit 2.
    ``dry_run`` reports and writes nothing. ``bug_id`` narrows it to that one bug (an
    unknown or closed one is a failure; one with a fix task already is nothing to do).
    ``every`` is the bulk form: with neither a bug nor ``every`` this is a preview (``dry_run``, ``preview`` true), because filing tasks for
    every open bug -- other agents' too -- was what a bare `bug file-tasks` did, and it
    listed them as if it had not (B-bug-file-tasks-no-id-files-all)."""
    if task_id and not bug_id:
        return O.failed(
            "bug.file_tasks",
            "pass a bug id with task; task cannot be used with every or a preview",
        )
    log, cfg, _st = _load(repo, agent)
    preview = not bug_id and not every
    dry_run = dry_run or preview
    asks_git = not dry_run and not task_id

    def screen(now) -> Asked:
        return _ask_bulk_scopes(log, cfg, now, bug_id) if asks_git else {}

    def moved(event, _asked: Asked) -> bool:
        return asks_git and event.kind.partition(".")[0] in ("bug", "item", "task", "phase")

    with screened_transaction(log, screen, moved) as (st, asked):
        # Checked on THIS fold, inside the lock: a bug filed or closed since `_load` counts.
        if bug_id:
            b = st.bugs.get(bug_id)
            if b is None:
                return O.failed("bug.file_tasks", f"no such bug {bug_id!r}", id=bug_id)
            if not b.open:
                return O.failed(
                    "bug.file_tasks",
                    f"bug {bug_id} is not open: nothing to file a task for",
                    id=bug_id,
                )
            if task_id:
                return _bind_existing_fix_task(log, st, b, task_id, cfg, dry_run=dry_run)
        result = _file_missing_tasks(log, cfg, st, bug_id, dry_run, asked)
    return _file_tasks_outcome(result, bug_id, dry_run, preview)
