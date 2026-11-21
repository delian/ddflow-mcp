"""`ddflow constellation sync`: make the log say what the manifest file says, and the reverse.

Split from `api.constellation` (the verbs) to keep each file small."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import constellation as CC
from ..core import defs as D
from ..core import outcome as O
from ..services.constellation import ManifestError, write
from .constellation import EVENT, _agrees, _context, _fail, _kind, _live_records
from .defs import def_record_unchecked, def_update


def _record_entries(repo: Path, cfg: Any, st: Any, members: list[CC.Member], agent: str):
    """Record every entry that has no record or differs from its live one (a hand edit).
    ``(recorded, updated, conflicts, failed)``; a member the log retired is a conflict."""
    kind = _kind()
    recorded: list[str] = []
    updated: list[str] = []
    conflicts: list[str] = []
    failed: list[dict[str, str]] = []
    for m in members:
        known = st.defs.get(D.key(kind.def_kind, m.id))
        if known is not None and not known.live:
            conflicts.append(m.id)
            continue
        if known is not None and _agrees(cfg, m, known.fields):
            continue
        write_ = def_update if known is not None else def_record_unchecked
        res = write_(
            repo,
            kind.def_kind,
            m.id,
            m.fields() | {"notes": m.notes},
            source=cfg.constellation.manifest,
            provenance={"via": "sync"},
            agent=agent,
        )
        if res.exit in (O.OK, O.NOTHING):
            (updated if known is not None else recorded).append(m.id)
        else:
            failed.append({"id": m.id, "why": res.reason})
    return recorded, updated, conflicts, failed


def _restorable(cfg: Any, live: dict[str, dict[str, Any]], have: set[str]):
    """``(members to write back, ids restored, ids unrestorable, failures)`` for the live
    records the file lacks. The log keeps no e-mail-shaped text, so a record whose remote it
    redacted cannot give the file its remote back."""
    members: list[CC.Member] = []
    unrestorable: list[str] = []
    failed: list[dict[str, str]] = []
    for rid in sorted(set(live) - have):
        f = {k: v for k, v in live[rid].items() if k in CC.FIELDS}
        if "[REDACTED" in str(f.get("remote", "")):
            unrestorable.append(rid)
            continue
        try:
            members.append(
                CC.from_table(
                    f,
                    default_name=cfg.constellation.default_name,
                    default_trust=cfg.constellation.default_trust,
                )
            )
        except ValueError as exc:
            failed.append({"id": rid, "why": str(exc)})
    return members, [m.id for m in members], unrestorable, failed


def _agree_note(conflicts: list[str], unrestorable: list[str]) -> str:
    note = ""
    if conflicts:
        note += f"; {', '.join(conflicts)} retired in the log but still in the file"
    if unrestorable:
        note += f"; {', '.join(unrestorable)} only in the log with a redacted remote: add it again"
    return note


def member_sync(repo: Path, *, agent: str = "") -> O.Outcome:
    """Make the log say what the file says, and the file hold what the log says.

    An entry with no record is recorded; one that differs from its live record (a hand edit) is
    updated in the record; a live record with no entry is written back into the file. A member
    the log retired but the file still lists is left and named (``conflicts``): ``remove`` or
    ``add`` it to say which is meant. Exit 2 when nothing needed saying."""
    ctx = _context(repo, agent, "sync")
    if isinstance(ctx, O.Outcome):
        return ctx
    cfg, st, members = ctx
    recorded, updated, conflicts, failed = _record_entries(repo, cfg, st, members, agent)
    back, restored, unrestorable, bad = _restorable(cfg, _live_records(st), {m.id for m in members})
    failed += bad
    data = {
        "recorded": recorded,
        "updated": updated,
        "restored": restored,
        "conflicts": conflicts,
        "unrestorable": unrestorable,
    }
    if failed:
        why = "; ".join(f"{f['id']} ({f['why']})" for f in failed)
        return _fail("sync", "could not record: " + why, **{**data, "restored": []})
    if restored:
        try:
            write(repo, cfg, [*members, *back])
        except (OSError, ManifestError) as exc:
            return _fail(
                "sync", f"could not write the manifest file: {exc}", **{**data, "restored": []}
            )
    if not (recorded or updated or restored):
        note = _agree_note(conflicts, unrestorable)
        msg = "nothing to record" + note if note else "the log and the manifest agree"
        return O.nothing(f"{EVENT}.sync", msg, **data)
    return O.ok(f"{EVENT}.sync", **data)
