"""A declared alias: a second name that acts as the holder of ONE lease (GR-identity).

COMP-ids-fast filed approvals under two names (a lane name and a shell's derived name). The
operator's decision is to MAP them, under limits that each have a test:

* declared explicitly, by the lease's holder or by the operator, never inferred from how two
  names look;
* it maps onto that lease's own holder and nothing else, so no agent can act as another lane;
* it dies with the lease: a release, an expiry or a new lease on the item ends it, because the
  declaration names the `lease.acquired` event that granted the lease;
* it is read only when resolving WHO a call is. What makes a call an agent's (`agent_marker`)
  never reads it, so no person-only act opens to an alias, and a verified token is never
  remapped.

The authority is the LOG: a `session.note` (source `identity.alias`) authored by the lease's
holder, naming the alias and the granting lease event. A file under `.ddflow/local/aliases/`
(git-ignored) is only an index that lets a project with no aliases skip reading the log; a
forged, copied or symlinked file maps nothing without that note. Trust: ddflow's identity is
self-declared (`--agent`), so writing a note as the holder is no more than passing the
holder's name; an alias grants nothing beyond that, and the journal makes it auditable. An
operator's declaration is journalled as the holder's too, marked `by: operator`.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path

from ..core.agentname import is_valid
from ..core.model import fold
from ..infra.fsio import replace_text
from ..infra.log import EventLog

DIR = ".ddflow/local/aliases"
SOURCE = "identity.alias"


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
    events = EventLog(repo, "alias-check").read_all()
    leases = _live_leases(events, grace_s)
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
    if any(e.agent == alias and e.kind == "lease.acquired" for e in events):
        return (
            False,
            f"{alias} has held a lease as itself: a lane's name cannot be an alias",
        )
    other = _bound(events, leases, alias)
    if other and other != lease.holder:
        return False, f"{alias} is already an alias of another lease ({other})"
    nonce = uuid.uuid4().hex  # names THIS declaration, so a revocation revokes only it
    d = alias_dir(repo)
    d.mkdir(parents=True, exist_ok=True)
    replace_text(d / f"{alias}.json", "{}", fsync=False)  # the index entry, no authority
    EventLog(repo, lease.holder).append(
        "session.note",
        item,
        {
            "item": item,
            "source": SOURCE,
            "alias": alias,
            "lease_event": lease.event,
            "nonce": nonce,
            "by": "operator" if operator else by,
            "text": f"alias {alias} declared for the holder of {item} ({lease.holder}) "
            f"by {'the operator' if operator else by}",
        },
    )
    # Another declaration may have landed between the read and the write: the earliest one in
    # the log wins, so verify ours stands, and revoke it (leaving nothing latent) if it lost.
    after = EventLog(repo, "alias-check").read_all()
    if _bound(after, _live_leases(after, grace_s), alias) != lease.holder:
        EventLog(repo, lease.holder).append(
            "session.note",
            item,
            {
                "item": item,
                "source": SOURCE,
                "alias": alias,
                "lease_event": lease.event,
                "revoked": True,
                "revokes": nonce,
                "text": f"alias {alias} for {item} lost a concurrent declaration and is revoked",
            },
        )
        return False, f"{alias} was declared concurrently for another lease: that one stands"
    return True, ""


def _live_leases(events, grace_s: int):
    """item -> live lease, from the log."""
    st = fold(events, strict=False)
    now = time.time()
    return {
        i: it.lease
        for i, it in st.items.items()
        if it.lease is not None and it.lease.live(now, grace_s)
    }


def _alias_notes(events, alias: str):
    """(event, data) of every well-formed alias note for ``alias``, in log order."""
    for e in events:
        d = e.data if isinstance(e.data, dict) else {}
        if e.kind == "session.note" and d.get("source") == SOURCE and d.get("alias") == alias:
            yield e, d


def _bound(events, leases, alias: str) -> str:
    """The holder ``alias`` is declared an alias of by a note the log still stands behind: a
    live lease whose granting event the note names, authored by that lease's holder, not
    revoked. A name that ever held a lease is a lane, not an alias; the EARLIEST valid
    declaration wins."""
    if any(e.agent == alias and e.kind == "lease.acquired" for e in events):
        return ""
    notes = list(_alias_notes(events, alias))
    revoked = {
        (e.agent, d.get("revokes")) for e, d in notes if d.get("revoked") and d.get("revokes")
    }
    for e, d in notes:
        item = d.get("item")
        lease = leases.get(item) if isinstance(item, str) else None
        nonce = d.get("nonce")
        if d.get("revoked") or not isinstance(nonce, str) or not nonce:
            continue  # fail closed: a declaration without a nonce cannot be revoked, so is never honoured
        if (e.agent, nonce) in revoked:
            continue
        if (
            lease
            and lease.event
            and d.get("lease_event") == lease.event
            and e.agent == lease.holder
        ):
            return lease.holder
    return ""


def mapped(repo: Path | str, name: str, *, grace_s: int = 0) -> str:
    """The holder ``name`` is a declared alias of, or "" (no alias, a stale or forged record,
    or a name that is itself a live holder). Reads the log only when an index entry for
    ``name`` exists, so a project with no aliases pays one file check."""
    repo = Path(repo)
    if not name or not is_valid(name) or not (alias_dir(repo) / f"{name}.json").is_file():
        return ""
    events = EventLog(repo, "alias-check").read_all()
    leases = _live_leases(events, grace_s)
    if any(h.holder == name for h in leases.values()):
        return ""
    holder = _bound(events, leases, name)
    return "" if holder == name else holder
