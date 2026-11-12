"""A declared alias: a second name that acts as the holder of ONE lease (GR-identity).

COMP-ids-fast filed approvals under two names (a lane name and a shell's derived name). The
operator's decision is to MAP them, under limits that each have a test:

* declared explicitly, by the lease's holder or by the operator, never inferred from how two
  names look;
* it maps onto that lease's own holder and nothing else, so no agent can act as another lane;
* it dies with the lease: a release, an expiry or a new lease on the item ends it, because the
  file binds the `lease.acquired` event that granted the lease;
* it is read only when resolving WHO a call is. What makes a call an agent's (`agent_marker`)
  never reads it, so no person-only act opens to an alias, and a verified token is never
  remapped.

Trust: ddflow's identity is self-declared (`--agent`), so an alias grants a caller nothing it
could not claim by passing the holder's name; the declaration is journalled (`session.note`)
so it can be audited. The record is one machine-local file per alias under `.ddflow/local/aliases/` (git-ignored: a
harness's names are this machine's), checked against the log on every read, so a forged or
stale file maps nothing.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from ..core.agentname import is_valid
from ..core.model import fold
from ..infra.fsio import replace_text
from ..infra.log import EventLog

DIR = ".ddflow/local/aliases"


def alias_dir(repo: Path | str) -> Path:
    return Path(repo) / DIR


def _live_leases(repo: Path, grace_s: int):
    """item -> live lease, from the log."""
    st = fold(EventLog(repo, "alias-check").read_all(), strict=False)
    now = time.time()
    return {
        i: it.lease
        for i, it in st.items.items()
        if it.lease is not None and it.lease.live(now, grace_s)
    }


def declare(
    repo: Path | str, item: str, alias: str, *, by: str, operator: bool = False, grace_s: int = 0
) -> tuple[bool, str]:
    """Bind ``alias`` to the live lease on ``item``. ``by`` is the declaring identity; the
    operator (a call that is not an agent's) passes ``operator=True``. (ok, why not)."""
    repo = Path(repo)
    if not is_valid(alias or ""):
        return False, f"{alias!r} is not a usable agent name"
    leases = _live_leases(repo, grace_s)
    lease = leases.get(item)
    if lease is None:
        return False, f"{item} has no live lease to carry an alias"
    if not operator and by != lease.holder:
        return (
            False,
            f"only the holder of {item} ({lease.holder}) or the operator may declare an alias",
        )
    if alias == lease.holder:
        return False, f"{alias} is already the holder's own name"
    if any(h.holder == alias for h in leases.values()):
        return False, f"{alias} is the name of a lane that holds a lease: it cannot be an alias"
    held = _read(repo, alias)
    if held and held.get("item") != item and _valid(held, leases) is not None:
        return False, f"{alias} is already an alias of another lease ({held.get('holder')})"
    d = alias_dir(repo)
    d.mkdir(parents=True, exist_ok=True)
    replace_text(
        d / f"{alias}.json",
        json.dumps({"item": item, "holder": lease.holder, "event": lease.event}),
        fsync=False,
    )
    # The audit: who declared what, in the log. Identity here is as self-declared as `--agent`
    # is, so an alias adds no power a caller lacks; the record makes the claim visible.
    EventLog(repo, by or "operator").append(
        "session.note",
        item,
        {
            "item": item,
            "source": "identity.alias",
            "text": f"alias {alias} declared for the holder of {item} ({lease.holder}) "
            f"by {by or 'the operator'}",
        },
    )
    return True, ""


def _read(repo: Path, alias: str) -> dict | None:
    f = alias_dir(repo) / f"{alias}.json"
    try:
        data = json.loads(f.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _valid(rec: dict, leases) -> str | None:
    """The holder the record maps to, when the log still says so; else None."""
    lease = leases.get(rec.get("item"))
    if (
        lease is None
        or not lease.event
        or rec.get("event") != lease.event
        or rec.get("holder") != lease.holder
    ):
        return None
    return lease.holder


def mapped(repo: Path | str, name: str, *, grace_s: int = 0) -> str:
    """The holder ``name`` is a declared alias of, or "" (no alias, a stale or forged record,
    or a name that is itself a live holder). Reads the log only when a record for ``name``
    exists, so a project with no aliases pays one directory check."""
    repo = Path(repo)
    if not name or not is_valid(name) or not (alias_dir(repo) / f"{name}.json").is_file():
        return ""
    rec = _read(repo, name)
    if rec is None:
        return ""
    leases = _live_leases(repo, grace_s)
    holder = _valid(rec, leases)
    if holder is None or holder == name or any(h.holder == name for h in leases.values()):
        return ""
    return holder
