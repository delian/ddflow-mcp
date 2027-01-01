"""What a `pins regenerate` vouches for (Bb63b008bba): application layer over `services.pins_cover`.

An approval, or a person's own run, covers the CONTENT of the behavioural pins it was about: the
`pins.regenerated` event names each file's git blob, and `ddflow merge` refuses a behavioural pin
whose blob no event names. A pin that is current but was re-recorded some other way has owed
content: the request shows it, and the approval covers it although nothing is re-recorded."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters import git as G
from ..config import Config
from ..core import clock
from ..core import outcome as O
from ..core.globs import under_any
from ..services import drift as DR
from ..services import pins as PN
from ..services import pins_cover as PC
from ..services import pins_evidence as PE
from ..services import pins_written as PW
from ..services.approvals import consume as CN
from ..services.approvals import policy as PO
from ..services.approvals.canon import Canon
from ._base import _load


@dataclass(frozen=True)
class PendingSpend:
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
    #: What each spend answered ("" = it landed): only a use that landed vouches for content.
    spent: list[str] = field(default_factory=list)


def spend_under_lock(primary: Path, agent: str, pending: PendingSpend) -> Callable[[], str]:
    """The `pins.regenerate` ``spend`` callback for pending ``spend``: spend the operator-granted
    approval (one use, under the log lock) INSIDE the per-tree lock, once a stale recipe is about
    to re-record. "" when it lands, else the refusal -- a run that reaches the lock after the
    single use went somewhere else is refused before re-recording anything (B91ec37faa1)."""

    def spend_once() -> str:
        log, cfg, _st = _load(primary, agent)
        spent = CN.spend(log, pending.canon, pending.spend, cfg=cfg)
        pending.spent.append("" if spent.ok else spent.message)
        return pending.spent[-1]

    return spend_once


def spend_deferred(primary: Path, agent: str, pending: PendingSpend, out: O.Outcome) -> None:
    """Spend a deferred standing-rule pins `stamp` only once a recipe has ACTUALLY re-recorded: a
    current pin or a refused/failed recipe re-records nothing, so the single use stays available
    for the retry (Bebbcb8261c)."""
    if not pending.stamp.get("deferred") or not any(
        p.get("regenerated") for p in out.data.get("pins", []) if isinstance(p, dict)
    ):
        return
    _consume_standing(primary, agent, pending)


def _consume_standing(primary: Path, agent: str, pending: PendingSpend) -> None:
    """Record the one use of a standing rule's deferred answer."""
    log, _cfg, _st = _load(primary, agent)
    PO.consume_policy(
        log,
        pending.stamp["ask"],
        agent=log.agent_id,
        verb=PO.PINS_VERB,
        digest=pending.stamp["digest"],
    )


def owed(primary: Path, repo: Path, agent: str, names: Iterable[str] | None) -> list[PC.Owed]:
    """The behavioural pin files of the recipes ``names`` (None = all) in the tree ``repo`` whose
    content nobody vouched for. Raises `CannotTell`."""
    log, cfg, _st = _load(primary, agent)
    try:
        known = PN.load_recipes(repo, Config.load(repo))
    except ValueError as exc:
        raise PC.CannotTell(str(exc)) from exc
    wanted = {r.name for r in known} if names is None else set(names)
    chosen = [r for r in known if r.name in wanted]
    if not PC.behavioural(cfg, chosen):
        return []
    return PC.owed_in_tree(repo, cfg, DR.base_of(primary, repo, cfg), chosen, log.read_all())


def _content(repo: Path, blob: str) -> bytes | None:
    if blob == PC.ABSENT:
        return None
    r = G.run(repo, "cat-file", "blob", blob, binary=True)
    if not r.ok:
        raise PC.CannotTell(f"git could not read {blob[:12]}: {r.err}")
    return r.out_bytes


def owed_preview(primary: Path, repo: Path, agent: str, names: Iterable[str] | None) -> PE.Preview:
    """The change the tree already holds with no record behind it, as the request shows it."""
    try:
        found = owed(primary, repo, agent, names)
        sides = {PC.named(o.path): (_content(repo, o.base), _content(repo, o.now)) for o in found}
    except PC.CannotTell as exc:
        return PE.Preview(unavailable=str(exc))
    after = PW.snapshot(repo, [o.path for o in found])
    return PE.Preview(PE.diffs_of(sides), after=after, sides=sides)


def record_event(
    primary: Path, agent: str, recipes: list[str], files: list[str], proved: str, **facts
) -> None:
    """The `pins.regenerated` event, on the agent's one claimed item (else `pins`)."""
    log, cfg, st = _load(primary, agent)
    now = clock.now_utc().timestamp()
    held = [
        i.id
        for i in st.items.values()
        if i.lease is not None
        and i.lease.holder == log.agent_id
        and i.lease.live(now, cfg.lease.grace_s)
    ]
    data = {"recipes": recipes, "files": files, "proved": proved, "agent": log.agent_id, **facts}
    log.append(PC.EVENT, held[0] if len(held) == 1 else "pins", data)


def record_shown(
    log, ask: str, shown: dict[str, str | None] | None, change: dict | None = None, **facts
) -> None:
    """Keep what the request ``ask`` showed the person, for the re-record it is spent on, and the
    ``change`` it is an approval of (`services.pins_same`)."""
    if ask and shown is not None:
        files = {PC.named(f): d or "" for f, d in shown.items()}
        data = {"approval": ask, "proved": "shown", "shown": files, "agent": log.agent_id, **facts}
        log.append(PC.EVENT, "pins", data | ({"change": change} if change else {}))


def _as_shown(log, repo: Path, approval: str, found: list[PC.Owed]) -> list[PC.Owed]:
    """Of ``found``, the files that hold what the request showed; all of them for a person's own
    run, a standing rule's answer, or a request that said its diff could not be computed."""
    kept = [
        e.data["shown"]
        for e in log.read_all()
        if e.kind == PC.EVENT and "shown" in e.data and e.data.get("approval") == approval
    ]
    if not approval or not kept:
        return found
    shown, now = kept[-1], PW.snapshot(repo, [o.path for o in found])
    return [o for o in found if shown.get(PC.named(o.path)) == (now.get(o.path) or "")]


def _answered_for(
    repo: Path, o: PC.Owed, rep: PN.Report, before: dict[str, str | None], known: list[PN.Recipe]
) -> bool:
    """Does this run stand behind the content ``o``: every recipe that owns the file ran, passed
    its check on it, and the file still is what they wrote, or else what was approved?"""
    owners = [p for p in rep.pins if under_any(o.path, p.files)]
    redone = [p for p in owners if p.regenerated]
    if {p.name for p in owners} != {r.name for r in known if under_any(o.path, r.files)}:
        return False  # `--only` left an owner out
    if any(p.error or p.unavailable for p in owners) or len(redone) not in (0, len(owners)):
        return False  # an owner that wrote nothing checked what was there before
    wrote = redone[0].wrote if redone else before
    return PW.snapshot(repo, [o.path]).get(o.path) == wrote.get(o.path)


def _stable(
    primary: Path,
    repo: Path,
    agent: str,
    rep: PN.Report,
    before,
    seen: list[PC.Owed],
    approval: str,
) -> list[PC.Owed]:
    """Of ``seen``, what the run answers for and still reads the same once that was checked: a
    file that changed in between, even one put back since, is left out. Raises `CannotTell`."""
    known = PN.load_recipes(repo, Config.load(repo))
    found = [o for o in seen if _answered_for(repo, o, rep, before, known)]
    found = _as_shown(_load(primary, agent)[0], repo, approval, found)
    again = owed(primary, repo, agent, [p.name for p in rep.pins]) if found else []
    return [o for o in found if o in again]


def _left_out(seen: list[PC.Owed], found: list[PC.Owed]) -> str:
    left = ", ".join(PC.named(o.path) for o in seen if o not in found)
    why = (
        "not on record (it is not what the approval's request showed, it changed while it was "
        "checked, or a recipe that owns it did not pass "
        "or did not run: `ddflow pins regenerate` with no --only runs them all)"
    )
    return f"{left}: {why}" if left else ""


def _record_vouched(
    primary: Path, agent: str, ran: list[PN.PinState], found: list[PC.Owed], approval: str
) -> None:
    # what was committed before anybody approved it is a change from where the branch forked
    pairs = {PC.named(o.path): [o.base if o.head == o.now else o.head, o.now] for o in found}
    facts: dict = {"vouched": pairs}
    if approval:
        facts["approval"] = approval
    names = [p.name for p in ran if any(under_any(o.path, p.files) for o in found)]
    proved = "approval" if approval else "person"
    record_event(primary, agent, names, [PC.named(o.path) for o in found], proved, **facts)


def settle(
    primary: Path,
    repo: Path,
    agent: str,
    rep: PN.Report,
    before: dict[str, str | None],
    *,
    approval: str,
    authorised: Callable[[bool], str],
) -> tuple[str, bool]:
    """Record what this run vouches for: ``(what to tell the caller, was it refused)``.

    ``authorised(redone)`` spends the approval when the run has not (nothing was re-recorded)
    and gives "" or why it does not stand; it is asked only when some content is owed a record.
    ``approval`` is the request's id, "" for a person."""
    ran = [p for p in rep.pins if not p.error and not p.unavailable]
    redone = any(p.regenerated for p in ran)
    try:
        seen = owed(primary, repo, agent, [p.name for p in ran])
        found = _stable(primary, repo, agent, rep, before, seen, approval)
    except PC.CannotTell as exc:
        return (
            f"what was re-recorded could not be put on record ({exc}); [merge].unapproved_pins applies",
            bool(approval) and not redone,
        )
    if not seen:
        return "", False
    said = _left_out(seen, found)
    if not found:
        return said, False
    if why := authorised(redone):
        return why, not redone
    _record_vouched(primary, agent, ran, found, approval)
    done = f"already current; its content is now on record: {', '.join(PC.named(o.path) for o in found)}"
    return said if redone else "\n".join(filter(None, [done, said])), False


def vouch(primary: Path, repo: Path, agent: str, rep, pending, before, out: O.Outcome) -> O.Outcome:
    """``out``, once the behavioural content this run stands behind is on record: what it
    re-recorded, and what was already there unapproved (the approval named both)."""

    def authorised(redone: bool) -> str:
        if pending is None:  # a person's own run
            return ""
        if redone:
            if pending.spend:
                return (
                    ""
                    if pending.spent == [""]
                    else (
                        "the approval was spent elsewhere: the new content is not on record "
                        "([merge].unapproved_pins applies to it)"
                    )
                )
            return "" if out.exit == O.OK else "a recipe failed: re-run for the rest"
        if pending.spend:
            return spend_under_lock(primary, agent, pending)()
        _consume_standing(primary, agent, pending)
        return ""

    said, refused = settle(
        primary,
        repo,
        agent,
        rep,
        before,
        approval=str(pending.stamp.get("ask", "")) if pending is not None else "",
        authorised=authorised,
    )
    if refused:
        return O.refused("pins", said, pins=out.data.get("pins", []))
    if said:
        out.data["note"] = "\n".join(filter(None, [out.data.get("note", ""), said]))
    return out
