"""`ddflow constellation` and MCP `ddflow_constellation`: the manifest of sibling projects.

A member is a record of the data kind ``constellation_member`` (events: ``def.recorded``,
``def.updated``, ``def.retired``; history, search and recall come from the record contract) and an
entry of the committed file `.ddflow/constellation.toml`. Every write checks first, records, then
writes the file; a record the file could not take is said so and ``sync`` closes the gap. Nothing
here reaches the network or a sibling's content: a member is a pointer.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

from ..core import constellation as CC
from ..core import defs as D
from ..core import outcome as O
from ..services.constellation import ManifestError, load, write
from ..services.guidance import deffields as DF
from . import record_lifecycle as LC
from . import records as R
from ._base import _load

EVENT = "constellation"
VERBS = ("list", "add", "edit", "remove", "history", "sync")


def _kind() -> R.RecordKind:
    return R.KINDS[CC.KIND]


def _fail(verb: str, why: str, **data: Any) -> O.Outcome:
    return O.failed(f"{EVENT}.{verb}", why, **data)


def _split_names(name: str, constellation: str, default: str) -> tuple[str, str]:
    """``name`` may be ``constellation.name``; the explicit ``constellation`` wins."""
    if "." in name and not constellation:
        constellation, _, name = name.partition(".")
    return constellation or default, name


def _row(m: CC.Member, live: bool = True) -> dict[str, Any]:
    return {"id": m.id, **m.fields(), "notes": m.notes, "recorded": live}


def _live_records(st: Any) -> dict[str, dict[str, Any]]:
    return {r.id: dict(r.fields) for r in st.defs.values() if r.kind == _kind().def_kind and r.live}


def _context(repo: Path, agent: str, verb: str):
    """``(cfg, state, members)`` or an Outcome that says why the manifest cannot be used."""
    _log, cfg, st = _load(repo, agent)
    try:
        return cfg, st, load(repo, cfg)
    except ManifestError as exc:
        return _fail(verb, str(exc), refused_write=True)


def _saved(verb: str, repo: Path, cfg: Any, members: list[CC.Member], out: O.Outcome) -> O.Outcome:
    """``out`` once the file says what the log now says; a failure that names the gap otherwise."""
    try:
        write(repo, cfg, members)
    except (OSError, ManifestError) as exc:
        return _fail(
            verb,
            f"recorded in the log but the manifest file could not be written ({exc}); "
            "`ddflow constellation sync` writes it",
            **out.data,
        )
    return out


def _put(repo: Path, st: Any, rid: str, fields: dict[str, Any], agent: str) -> O.Outcome:
    """Record ``fields`` as the member ``rid``: new, or brought back after a removal."""
    held = st.defs.get(D.key(_kind().def_kind, rid))
    if held is not None and not held.live:
        return R.record_revise(
            repo, _kind(), rid, fields, reason="added to the manifest again", agent=agent
        )
    return R.record_add(repo, _kind(), rid, fields, agent=agent)


def _agrees(cfg: Any, m: CC.Member, stored: dict[str, Any]) -> bool:
    """Whether the record ``stored`` holds what ``m`` says, as the log holds text (redacted)."""
    mine = DF.logged(m.fields() | {"notes": m.notes}, cfg, _kind().def_kind)
    return all(stored.get(k, "") == v for k, v in mine.items())


def _check(fields: dict[str, Any]) -> str:
    return CC.problem({"notes": "", **fields})


def member_add(
    repo: Path,
    *,
    name: str,
    remote: str,
    role: str,
    trust: str = "",
    constellation: str = "",
    notes: str = "",
    agent: str = "",
) -> O.Outcome:
    """Add one member: to the record log and to the manifest file."""
    ctx = _context(repo, agent, "add")
    if isinstance(ctx, O.Outcome):
        return ctx
    cfg, st, members = ctx
    c = cfg.constellation
    constellation, name = _split_names(name, constellation, c.default_name)
    fields = {
        "constellation": constellation,
        "name": name,
        "remote": remote.strip(),
        "role": role,
        "trust": trust or c.default_trust,
        "notes": notes,
    }
    if why := _check(fields):
        return _fail("add", why)
    rid = CC.member_id(constellation, name)
    if any(m.id == rid for m in members):
        return O.refused(
            f"{EVENT}.add", f"member {rid!r} is already in the manifest; edit changes it"
        )
    live = _live_records(st)
    if len(set(live) | {m.id for m in members}) >= c.max_members:
        return O.refused(
            f"{EVENT}.add",
            f"the manifest holds {c.max_members} members, the most [constellation].max_members allows",
        )
    out = _put(repo, st, rid, CC.Member(**fields).fields(), agent)
    if out.exit != O.OK:
        return out
    member = CC.Member(**fields)
    return _saved(
        "add", repo, cfg, [*members, member], O.ok(f"{EVENT}.add", member=_row(member), id=rid)
    )


def member_edit(
    repo: Path,
    *,
    name: str,
    constellation: str = "",
    remote: str = "",
    role: str = "",
    trust: str = "",
    notes: str | None = None,
    agent: str = "",
) -> O.Outcome:
    """Change the named fields of one member (the log and the file)."""
    ctx = _context(repo, agent, "edit")
    if isinstance(ctx, O.Outcome):
        return ctx
    cfg, st, members = ctx
    constellation, name = _split_names(name, constellation, cfg.constellation.default_name)
    rid = CC.member_id(constellation, name)
    held = next((m for m in members if m.id == rid), None)
    if held is None:
        return _fail("edit", f"no member {rid!r} in the manifest; add it first")
    changes = {k: v for k, v in (("remote", remote.strip()), ("role", role), ("trust", trust)) if v}
    if notes is not None:
        changes["notes"] = notes
    if not changes:
        return O.nothing(f"{EVENT}.edit", f"member {rid}: no field given to change", id=rid)
    fields = {**held.fields(), "notes": held.notes, **changes}
    if why := _check(fields):
        return _fail("edit", why)
    member = CC.Member(**fields)
    if member == held:
        return O.nothing(f"{EVENT}.edit", f"member {rid}: nothing changed", id=rid)
    known = st.defs.get(D.key(_kind().def_kind, rid))
    if known is not None and known.live:
        out = R.record_edit(
            repo, _kind(), rid, member.fields() | {"notes": member.notes}, agent=agent
        )
    else:  # in the file but never recorded, or retired: record it whole
        out = _put(repo, st, rid, member.fields(), agent)
    if out.exit != O.OK:
        return out
    rest = [m for m in members if m.id != rid]
    return _saved(
        "edit", repo, cfg, [*rest, member], O.ok(f"{EVENT}.edit", member=_row(member), id=rid)
    )


def member_remove(
    repo: Path, *, name: str, reason: str, constellation: str = "", agent: str = ""
) -> O.Outcome:
    """Remove one member: its record is retired (the history stays) and its entry leaves the file."""
    if not (reason or "").strip():
        return _fail("remove", "a reason is required: it is kept in the member's history")
    ctx = _context(repo, agent, "remove")
    if isinstance(ctx, O.Outcome):
        return ctx
    cfg, st, members = ctx
    constellation, name = _split_names(name, constellation, cfg.constellation.default_name)
    rid = CC.member_id(constellation, name)
    if not any(m.id == rid for m in members):
        return _fail("remove", f"no member {rid!r} in the manifest")
    known = st.defs.get(D.key(_kind().def_kind, rid))
    if known is None or not known.live:  # in the file only: say so in the log, then retire it
        held = next(m for m in members if m.id == rid)
        out = _put(repo, st, rid, held.fields(), agent)
        if out.exit != O.OK:
            return out
    out = R.record_remove(repo, _kind(), rid, reason=reason, agent=agent)
    if out.exit != O.OK:
        return out
    rest = [m for m in members if m.id != rid]
    return _saved(
        "remove", repo, cfg, rest, O.ok(f"{EVENT}.remove", id=rid, removed_because=reason)
    )


def member_list(repo: Path, *, constellation: str = "", agent: str = "") -> O.Outcome:
    """The manifest's members (one constellation, or all) and where the log disagrees with it."""
    ctx = _context(repo, agent, "list")
    if isinstance(ctx, O.Outcome):
        return ctx
    cfg, st, members = ctx
    live = _live_records(st)
    shown = [m for m in members if not constellation or m.constellation == constellation]
    rows = [_row(m, m.id in live) for m in sorted(shown, key=lambda m: (m.constellation, m.name))]
    differing = sorted(
        {m.id for m in members if m.id not in live or not _agrees(cfg, m, live[m.id])}
        | (set(live) - {m.id for m in members})
    )
    return O.ok(f"{EVENT}.list", rows=rows, total=len(rows), out_of_step=differing)


def member_history(repo: Path, *, name: str, constellation: str = "", agent: str = "") -> O.Outcome:
    """Every event of one member, oldest first (the record contract's history)."""
    _log, cfg, _st = _load(repo, agent)
    constellation, name = _split_names(name, constellation, cfg.constellation.default_name)
    return LC.record_history(repo, _kind(), CC.member_id(constellation, name), agent=agent)


def _call_add(repo: Path, name: str, group: str, agent: str, a: dict[str, Any]) -> O.Outcome:
    if not (a.get("remote") and a.get("role")):
        return _fail("add", "add needs name, remote and role")
    return member_add(
        repo,
        name=name,
        constellation=group,
        notes=str(a.get("notes") or ""),
        agent=agent,
        **{k: str(a.get(k) or "") for k in ("remote", "role", "trust")},
    )


def _call_edit(repo: Path, name: str, group: str, agent: str, a: dict[str, Any]) -> O.Outcome:
    notes = a.get("notes")
    return member_edit(
        repo,
        name=name,
        constellation=group,
        notes=None if notes is None else str(notes),
        agent=agent,
        **{k: str(a.get(k) or "") for k in ("remote", "role", "trust")},
    )


def _call_remove(repo: Path, name: str, group: str, agent: str, a: dict[str, Any]) -> O.Outcome:
    return member_remove(
        repo, name=name, reason=str(a.get("reason") or ""), constellation=group, agent=agent
    )


def _call_history(repo: Path, name: str, group: str, agent: str, a: dict[str, Any]) -> O.Outcome:
    return member_history(repo, name=name, constellation=group, agent=agent)


def _call_sync(repo: Path, name: str, group: str, agent: str, a: dict[str, Any]) -> O.Outcome:
    return importlib.import_module("ddflow.api.constellation_sync").member_sync(repo, agent=agent)


#: Verb -> (the function, whether it names a member).
_CALLS = {
    "add": (_call_add, True),
    "edit": (_call_edit, True),
    "remove": (_call_remove, True),
    "history": (_call_history, True),
    "list": (
        lambda repo, name, group, agent, a: member_list(repo, constellation=group, agent=agent),
        False,
    ),
    "sync": (_call_sync, False),
}


def constellation(repo: Path, *, verb: str = "list", agent: str = "", **a: Any) -> O.Outcome:
    """One verb of the command, as both surfaces call it."""
    if verb not in _CALLS:
        return _fail(verb or "?", f"verb must be one of {', '.join(VERBS)}")
    call, needs_name = _CALLS[verb]
    name = str(a.get("name") or "")
    if needs_name and not name:
        return _fail(verb, f"{verb} needs a member name")
    return call(repo, name, str(a.get("constellation") or ""), agent, a)
