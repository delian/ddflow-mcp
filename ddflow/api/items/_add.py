"""Adding phases and tasks, and closing imported phases (`phase_add`, `task_add`)."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import ddflow.api._dedupe as DD
from ddflow.api import items as _items

from ...config import csv_list
from ...core import flow as F
from ...core import globspec as GS
from ...core import graph_needs as GN
from ...core import outcome as O
from ...core.defaults import DEFAULT_PRIORITY
from ...services import choices as CH
from ...services import items as IT
from ...services import leases as L
from ...services import phase_close as PC
from ...services import phase_complete as PCC
from ...services.intent import written_at as WA
from ...services.logview import screened_transaction
from ._edit import _bad_line

#: The event families of the records the duplicate check reads.
_RECORD_FAMILIES = frozenset(
    {"task", "phase", "bug", "lesson", "research", "decision", "memory", "record"}
)
#: `<family>.updated` fields that change none of a record's words.
_SCHEDULING_FIELDS = frozenset(
    {"priority", "globs", "needs", "needs_apply", "tags", "resources", "line", "inherit"}
    | {WA.WRITTEN_AT}  # recorded beside a globs edit: the commit, none of the record's words
)


def phase_complete(repo: Path, item: str, *, approval: str = "", agent: str = "") -> O.Outcome:
    """Retire a phase whose every task is done or abandoned, for a person directly and
    for an agent only by an operator approval.

    Distinct from `phase close` (imported work only) and from `complete` (an item's own
    pipeline): this is the deliberate retire, gated behind the operator for an agent, and it
    records `phase.completed` with the evidence. The api loads the config too, which the
    approval gate reads for the use window.
    """
    log, cfg, _st = _items._load(repo, agent)
    return PCC.complete(log, cfg, item, approval=approval, agent=agent)


def phase_close(
    repo: Path,
    item: str,
    *,
    imported: bool = False,
    base: str = "main",
    dry_run: bool = False,
    agent: str = "",
) -> O.Outcome:
    """Close a phase whose every task is done or abandoned, without a phase gate pipeline.

    Two doors, one verb (CO-phase-close). ``imported`` is the door for a phase `ddflow
    import` created (its imported source is the evidence). The default is the WORKED door:
    `ddflow phase close ID` checks every task's recorded merge sha is an ancestor of ``base``
    (or a landing equivalent is recorded), then records `item.completed` with the evidence --
    `--dry-run` prints the same check without writing.
    """
    log, cfg, _st = _items._load(repo, agent)
    if imported and dry_run:
        return O.refused(
            "phase.close",
            "`--dry-run` is the worked door's; the imported door closes directly -- drop "
            "`--dry-run` or drop `--imported`",
            id=item,
        )
    if imported:
        return PC.close(log, item, imported=True, agent=agent)

    def screen(st):
        return PC.ask_landings(st, repo, item, base=base)

    def moved(event, _asked) -> bool:
        return event.kind.partition(".")[0] in ("item", "task", "phase")

    with screened_transaction(log, screen, moved) as (now, asked):
        return PC.close_worked(
            log, now, repo, item, base=base, cfg=cfg, dry_run=dry_run, agent=agent, asked=asked
        )


def _changes_a_record(event) -> bool:
    """Does ``event`` file a record the duplicate check reads, or change one's words? An
    update of scheduling fields only does not."""
    if event.kind.partition(".")[0] not in _RECORD_FAMILIES and event.kind != "item.resolved":
        return False
    if not event.kind.endswith(".updated"):
        return True
    fields = event.data.get("fields", event.data)
    return not set(fields) <= _SCHEDULING_FIELDS


@contextlib.contextmanager
def _screened(log, record, answer, check: Callable[[], DD.Checked]) -> Iterator[DD.Checked]:
    """The events lock, held for an add whose duplicate check already ran outside it.

    The check reads the index and every record, which on a big log takes seconds. It runs
    again only when something appended since bears on its answer -- a record filed or
    reworded, or anything about one it named (a claim on the one it would extend) -- so
    what another agent filed, edited or claimed meanwhile is still seen. ``check`` is the
    door's own `DD.check_add` (on the log as it is when called), so it runs more than once."""

    def bears_on(event, chk: DD.Checked) -> bool:
        if _changes_a_record(event):
            return True
        named = {record.rid, answer.target if answer else "", *(r["id"] for r in chk.shown)}
        if chk.extension:
            named.add(chk.extension["target"])
        return event.subject in named

    with screened_transaction(log, lambda _st: check(), bears_on) as (_st, chk):
        yield chk


def _intake_freeze(st, cfg, item: str) -> tuple[O.Outcome | None, str]:
    """The intake-freeze verdict for a new phase (D-scope-focus-2026-11): the refusal to
    return verbatim (or `None` to proceed) and the warning to attach when it is only a
    warning. Bugs and the Now list are never checked here -- they are neither of them a new
    phase, so `bug found` and `task add` stay outside the freeze."""
    if cfg.intake.freeze == "off":
        return None, ""
    open_tasks = sum(1 for t in st.tasks("") if not t.terminal)
    if open_tasks < cfg.intake.freeze_at:
        return None, ""
    if cfg.intake.freeze == "enforce":
        return (
            O.refused(
                "phase.added",
                f"{open_tasks} tasks are open, at or above the intake freeze of "
                f"{cfg.intake.freeze_at}: no new phase until fewer are open -- finish open "
                f"work under existing phases, or raise the threshold with "
                f"`ddflow config --set intake.freeze_at <n>` (or turn the check off with "
                f"`ddflow config --set intake.freeze 'off'`).",
                id=item,
                open_tasks=open_tasks,
                freeze_at=cfg.intake.freeze_at,
            ),
            "",
        )
    return None, (
        f"{open_tasks} tasks are open, at or above the intake freeze of "
        f"{cfg.intake.freeze_at}; {item} was still added (intake.freeze is 'warn'). "
        f"Set `ddflow config --set intake.freeze enforce` once the freeze should refuse."
    )


def phase_add(  # noqa: PLR0913 -- BACKLOG B179: the same draft record as task_add
    repo: Path,
    item: str,
    *,
    title: str = "",
    needs: str = "",
    globs: str = "",
    body: str = "",
    tags: str = "",
    priority: int = DEFAULT_PRIORITY,
    line: str = "",
    readd: bool = False,
    answer: DD.Answer | None = None,
    agent: str = "",
    allow_unknown_needs: bool = False,
    needs_apply: str = "",
) -> O.Outcome:
    """Add a phase — an umbrella that completes when its tasks do.

    ``line`` puts the whole phase on a release line; its tasks inherit it. An id already
    in the queue is REFUSED; ``readd`` lets a removed one come back. A phase that reads
    like an existing record is refused until ``answer`` says what it is (``_dedupe``).
    """
    bad = IT.bad_id(item) or IT.bad_title(title) or GS.problem(GS.parse(globs))
    if bad:
        return O.failed("phase.added", bad, id=item)
    log, cfg, st = _items._load(repo, agent)
    needs_apply = needs_apply or cfg.phases.needs_apply_default
    if needs_apply not in GN.NEEDS_APPLY:
        return O.failed(
            "phase.added", f"--needs-apply is one of {', '.join(GN.NEEDS_APPLY)}", id=item
        )
    bad = _bad_line(cfg, line) if line else ""
    if bad:
        return O.failed("phase.added", bad, id=item)
    bad = IT.unknown_needs(st, csv_list(needs)) if not allow_unknown_needs else ""
    if bad:
        return O.failed("phase.added", bad, id=item)
    record = DD.Record(kind="phase", event_kind="phase.added", rid=item, title=title, body=body)
    written = WA.stamp(repo)  # git, asked before the events lock
    onto = _stamps_onto(repo, st, answer, written)
    with _screened(
        log, record, answer, lambda: DD.check_add(repo, log, cfg, L._fold(log), record, answer)
    ) as chk:
        st = L._fold(log)
        taken = IT.taken(st, item, readd=readd)
        if taken:
            return O.refused("phase.added", taken, id=item)
        freeze_refusal, freeze_warn = _intake_freeze(st, cfg, item)
        if freeze_refusal is not None:
            return freeze_refusal
        if chk.refusal is not None:
            return chk.refusal
        if chk.extension:
            return DD.extend(
                log, cfg, chk, "phase.added", st=st, globs=GS.parse(globs),
                written=_stamp_onto(onto, st, chk.extension["target"]),
            )  # fmt: skip
        log.append(
            "phase.added",
            item,
            {
                "title": title,
                "needs": csv_list(needs),
                "globs": GS.parse(globs),
                "body": body,
                "tags": csv_list(tags),
                "priority": priority,
                "line": line,
                "needs_apply": needs_apply,
                **({WA.WRITTEN_AT: written} if written else {}),
                **chk.fields,
            },
        )
        DD.after_add(log, cfg, item, chk)
    return O.ok("phase.added", id=item, warning=freeze_warn, **chk.data())


def _port_of_lines(st, cfg, port_of: str, wanted: list[str]) -> tuple[list[str], str]:
    """The lines a follow-up to ``port_of`` must reach (B180), or the reason it cannot."""

    if wanted:
        return wanted, "--port-of takes its lines from that fix: drop --line/--lines"
    origin = st.items.get(port_of)
    if origin is None:
        return [], f"--port-of: no such item {port_of!r}"
    if origin.removed:
        return [], f"--port-of: {origin.id!r} was removed"
    origin = st.items.get(origin.port_of) or origin
    if origin.removed:
        return [], f"--port-of: {origin.id!r} was removed"
    family = [origin, *(o for o in st.items.values() if o.port_of == origin.id and not o.removed)]
    lines = (F.effective_line(st, o) or cfg.flow.current_line for o in family)
    return list(dict.fromkeys(lines)), ""


def _wanted_lines(st, cfg, line: str, lines: str, port_of: str) -> tuple[list[str], str]:
    """The release lines an added task must reach, or the reason it cannot."""
    wanted = csv_list(lines) or ([line] if line else [])
    if port_of:
        wanted, bad = _port_of_lines(st, cfg, port_of, wanted)
        if bad:
            return [], bad
    for ln in wanted:
        if bad := _bad_line(cfg, ln):
            return [], bad
    return wanted, ""


def _add_ports(
    log, st, cfg, base, plan, title: str, tags: str, readd: bool
) -> tuple[list[str], str]:
    """Write one port task per other release line of ``plan``: (their ids, the problem)."""
    item = base.id
    ports: list[str] = []
    for ln, frm in plan.ports if plan else []:
        source = item if frm < 0 else ports[frm]
        pid = f"{item}@{ln}"
        port = replace(
            base,
            id=pid,
            title=f"{title or item} (port to {ln})",
            needs=[source],
            line=ln,
            tags=[*csv_list(tags), "port"],
            extra={
                **base.extra,
                "port_of": item,
                "port_from": source,
                "port_strategy": plan.strategy,
            },
        )
        added = IT.add_task(
            log,
            st,
            cfg,
            port,
            dedupe="a port of the fix just checked: one per release line",
            readd=readd,
        )
        if not added.ok:
            return ports, added.problem
        ports.append(pid)
    return ports, ""


def _kind_field(kind: str) -> str | None:
    """The payload's `kind`: None (not written) for a plain task."""
    return kind if kind and kind != "task" else None


def _csv_none_when_empty(v: str) -> list[str] | None:
    """A comma list, or None (field not written) when empty."""
    return csv_list(v) or None


def _edges_problem(st, parent: str, needs: str, allow_unknown_needs: bool) -> str:
    """Why the new task's parent or ``needs`` cannot stand, or ""."""
    bad = IT.missing_parent(st, parent)
    if bad or allow_unknown_needs:
        return bad
    return IT.unknown_needs(st, csv_list(needs))


def _edge_refusal(bad: str, item: str) -> O.Outcome:
    """The task-add reply for an edge that cannot stand: a typo'd parent or need fails."""
    return O.failed("task.added", bad, id=item)


@dataclass
class TaskDraft:
    """The user-facing task input, named once for argparse, MCP and the API.

    CSV strings stay strings here because argparse flags and MCP JSON fields use the same
    notation; ``task_add`` parses them once into the existing ``services.items.TaskDraft``
    that owns the event payload. ``answer`` remains the one bundled dedupe relation.
    """

    id: str
    title: str = ""
    parent: str = ""
    needs: str = ""
    globs: str = ""
    body: str = ""
    estimate_lines: int | None = None
    tags: str = ""
    priority: int | None = None
    line: str = ""
    lines: str = ""
    port_of: str = ""
    resources: str = ""
    kind: str = ""
    readd: bool = False
    answer: DD.Answer | None = None
    allow_unknown_needs: bool = False


def _written(repo: Path, base: IT.TaskDraft) -> IT.TaskDraft:
    """``base`` with the commit it is written against (`services.intent.written_at`): git, asked
    before the events lock. The ports generated from it carry the same one. No commit, no field."""
    written = WA.stamp(repo)
    return replace(base, extra={**base.extra, WA.WRITTEN_AT: written}) if written else base


def _stamps_onto(
    repo: Path, st, answer, default: dict[str, str] | None
) -> dict[str, dict[str, str]]:
    """``{an item's base: the stamp taken on it}`` for an add the duplicate screen may answer
    ONTO an existing item, whose globs it then widens: ``""`` is the default branch (``default``,
    already asked), and the item the answer names adds its own base when it is bound to one.
    Git, asked before the events lock."""
    stamps = {"": default} if default else {}
    onto = st.items.get(getattr(answer, "target", "") or "")
    if onto is not None and onto.base:
        stamps[onto.base] = WA.stamp(repo, onto.base)
    return stamps


def _stamp_onto(stamps: dict[str, dict[str, str]], st, target: str) -> dict[str, str]:
    """The stamp for widening ``target``, read under the lock: the one taken on the base it has
    NOW, else none (a base nobody asked git about is not asked here, and nothing is claimed)."""
    it = st.items.get(target)
    return (stamps.get(it.base) or {}) if it is not None else {}


def _task_draft(draft: TaskDraft | str, legacy: dict[str, Any]) -> TaskDraft:
    """Normalize the legacy item/keyword call through the one input record."""
    if isinstance(draft, str):
        return TaskDraft(draft, **legacy)
    if legacy:
        raise TypeError("task_add takes a TaskDraft, not TaskDraft plus keyword fields")
    return draft


def task_add(
    repo: Path,
    draft: TaskDraft | str,
    *,
    agent: str = "",
    **legacy: Any,
) -> O.Outcome:
    """Add a task from ``draft`` (legacy keyword callers are normalized to one). Its
    parent may be a phase OR another task (making it a sub-task).

    ``line`` puts it on one release line. ``lines`` (comma-separated) files a fix that
    must reach SEVERAL: the task is written on the line `port_strategy` dictates and a
    port item is generated for each other line -- `<id>@<line>`, an ordinary task with
    its own branch, gates and merge, which starts once what it carries has landed.
    ``port_of`` names an earlier fix: this is a FOLLOW-UP to it and takes the lines that
    fix reached (B180), so its ports carry what THIS one lands. Naming one of the earlier
    fix's ports resolves to the fix. It cannot be combined with ``line``/``lines``.

    Tasks can be added at ANY time, including while their parent is being worked: a task
    that turns out to contain two things is the normal case, not an exception, and a
    queue that cannot absorb that discovery pushes the work into someone's head.

    An id already in the queue is REFUSED: adding never changes an item, `update` does.
    ``readd`` lets a REMOVED id come back with the new definition.

    A task that reads like an existing record is REFUSED until ``answer`` says what it is
    (``api._dedupe``): ``new``, or ``extends`` / ``duplicate_of`` / ``related`` a record.
    ``answer`` is one bundled parameter, not three (BACKLOG B179).
    """

    draft = _task_draft(draft, legacy)
    item = draft.id
    base = IT.TaskDraft(
        item,
        parent=draft.parent,
        globs=GS.parse(draft.globs),
        body=draft.body,
        estimate_lines=draft.estimate_lines,
        tags=csv_list(draft.tags),
        priority=draft.priority,
        resources=_csv_none_when_empty(draft.resources),
        kind=_kind_field(draft.kind),
    )
    bad = IT.problem_of_add(base, draft.title)
    if bad:
        return O.failed("task.added", bad, id=item)
    log, cfg, st = _items._load(repo, agent)
    bad = _edges_problem(st, draft.parent, draft.needs, draft.allow_unknown_needs)
    if bad:
        return _edge_refusal(bad, item)
    wanted, bad = _wanted_lines(st, cfg, draft.line, draft.lines, draft.port_of)
    if bad:
        return O.failed("task.added", bad, id=item)
    base = _written(repo, base)
    onto = _stamps_onto(repo, st, draft.answer, base.extra.get(WA.WRITTEN_AT))
    record = DD.Record(
        kind="task",
        event_kind="task.added",
        rid=item,
        title=draft.title,
        body=draft.body,
        item=draft.parent,
    )
    with _screened(
        log,
        record,
        draft.answer,
        lambda: DD.check_add(repo, log, cfg, L._fold(log), record, draft.answer),
    ) as chk:
        st = L._fold(log)
        taken = IT.taken(st, item, readd=draft.readd)
        if taken:
            return O.refused("task.added", taken, id=item)
        if chk.refusal is not None:
            return chk.refusal
        if chk.extension:
            return DD.extend(
                log, cfg, chk, "task.added", st=st, globs=GS.parse(draft.globs),
                written=_stamp_onto(onto, st, chk.extension["target"]),
            )  # fmt: skip
        plan = None
        adopted: list[str] = []
        if len(set(wanted)) > 1:
            clash = [f"{item}@{ln}" for ln in wanted if f"{item}@{ln}" in st.items]
            if clash:
                return O.failed("task.added", f"{', '.join(clash)} already exist", id=item)
            # The first fix filed across lines is where the strategy starts to matter: an
            # unmade choice is defaulted HERE, on the record, and followed from now on.
            adopted = CH.adopt_defaults(log, cfg, ["port_strategy"])
            plan = F.plan_ports(cfg, wanted, cfg.flow.port_strategy)
        author_line = plan.author if plan else (wanted[0] if wanted else "")
        main = replace(base, title=draft.title, needs=csv_list(draft.needs), line=author_line)
        added = IT.add_task(log, st, cfg, main, dedupe=chk, readd=draft.readd)
        if not added.ok:
            return (O.refused if added.refused else O.failed)("task.added", added.problem, id=item)
        DD.after_add(log, cfg, item, chk)
        ports, bad = _add_ports(log, st, cfg, base, plan, draft.title, draft.tags, draft.readd)
        if bad:
            return O.failed("task.added", bad, id=item)
        # Giving a task its first child turns it into an umbrella: its lease is released
        # (`split` does the same), see `IT.release_umbrella`.
        released = IT.release_umbrella(
            log, st, draft.parent, note=f"became an umbrella when {item} was added"
        )
    return O.ok(
        "task.added",
        id=item,
        parent=draft.parent,
        released_parent_lease=released,
        line=plan.author if plan else (wanted[0] if wanted else ""),
        ports=ports,
        port_strategy=plan.strategy if plan else "",
        port_note=plan.note if plan else "",
        defaulted=adopted,
        **chk.data(),
    )
