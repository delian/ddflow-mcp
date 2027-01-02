"""A `pins.regenerate` approval whose pin files moved since it was asked: it holds while the change
is the one the person saw (B-pin-approval-voided-by-each-sync). Application layer over
`services.pins_same`; nothing here answers a request or widens what was approved."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..config import Config
from ..core.handlers.asks import ANSWERED, APPROVAL, PENDING, asks_of, status
from ..services import pins_cover as PC
from ..services import pins_same as PS
from ..services.approvals import consume as CN
from ..services.approvals.canon import Canon
from ..services.logview import log_view_of, view_events, view_state
from .pin_evidence import Previews


def _names(stale: str) -> list[str]:
    """The recipes of a `--all` listing (`pin_all.listing`), whatever the digest and place of each."""
    return sorted(part.partition(":")[0] for part in stale.split(", "))


def asked_as(row: dict[str, Any], canon: Canon) -> Canon | None:
    """The command ``row`` was asked for, when only the recorded pin files set it apart from
    ``canon``: the same recipe, or the same set of them. None when it is another command."""
    try:
        rec = json.loads(row["canon"])
        args, state = dict(rec["args"]), str(rec["state"])
    except (KeyError, TypeError, ValueError):
        return None
    now = dict(canon.args)
    if set(args) != set(now) or _names(args.pop("stale", "")) != _names(now.pop("stale", "")):
        return None
    was = replace(canon, args=rec["args"], state=state)
    return was if args == now and was.digest() == row["digest"] else None


def _shown(log, row: dict[str, Any]) -> PS.Change:
    """The change the request showed. The record is found by the fingerprint in the text the person
    answered, so a record added later cannot put another change in its place."""
    want = PS.shown_in(row["text"])
    if not want:
        raise PS.CannotCompare("its request recorded no change to compare with")
    for e in view_events(log):
        change = e.data.get("change") if e.kind == PC.EVENT else None
        if isinstance(change, dict) and PS.fingerprint(change) == want:
            return change
    raise PS.CannotCompare("the record of the change it showed is missing")


def _now(previews: Previews) -> PS.Change:
    change = previews.change()
    if change is None:
        why = previews.get().unavailable or previews.owed().unavailable
        raise PS.CannotCompare(why or "the change could not be worked out")
    return change


def carried(
    log, cfg: Config, repo: Path, canon: Canon, ask_id: str, previews: Previews
) -> tuple[Canon | None, CN.Decision]:
    """``(the command the approval is spent as, the verdict)`` for an approval that is of other
    recorded pin files than ``canon``. Refused, with why, unless the change is the very same."""
    row = asks_of(view_state(log)).get(ask_id)
    was = asked_as(row, canon) if row is not None else None
    if was is None or was == canon:
        return None, CN.check(log, canon, ask_id, cfg=cfg)
    held = CN.check(log, was, ask_id, cfg=cfg)
    if not held.ok:
        return None, held  # not answered, denied, spent or too old: whatever the change is
    again = "Request a new approval (`--approval request`): the person then sees it as it is now."
    try:
        other = PS.difference(repo, _shown(log, row), _now(previews))
    except PS.CannotCompare as exc:
        why = f"the pin files have moved since {ask_id} was asked, and whether the change is still the same could not be checked: {exc}"
        return None, CN.Decision(False, f"refusing: {why}. {again}", ask_id=ask_id)
    if other:
        why = (
            f"{ask_id} is an approval of another change than this re-record would make now: {other}"
        )
        return None, CN.Decision(False, f"refusing: {why}. {again}", ask_id=ask_id)
    return was, held


def already_asked(
    log, cfg: Config, repo: Path, state, canon: Canon, previews: Previews
) -> CN.Decision | None:
    """The request for this very change that waits for the person or was approved and not used,
    asked before the pin files moved; None when there is none. The log is read once for all of
    them: there is a row for every pin approval the project ever asked for."""
    with log_view_of(log):
        for row in asks_of(state).values():
            if row["type"] != APPROVAL or row["subject"] != canon.subject():
                continue
            was = asked_as(row, canon)
            if was is None or was == canon or status(row) not in (PENDING, ANSWERED):
                continue
            try:
                if PS.difference(repo, _shown(log, row), _now(previews)):
                    continue
            except PS.CannotCompare:
                continue
            # last: it looks the person's answer up where it was given, seconds for each
            waits = status(row) == PENDING and row["requested_by"] == canon.agent
            if not waits and not CN.check(log, was, row["id"], cfg=cfg).ok:
                continue
            said = "main moved, and the change is still the one this request shows."
            if waits:
                text = CN.route(row["id"], canon, new=False, repo=CN._route_repo(log))
                return CN.Decision(False, f"refusing: {text} ({said})", ask_id=row["id"])
            use = f"{row['id']} approved it: re-run this command with --approval {row['id']}"
            return CN.Decision(False, f"refusing: {use} ({said})", ask_id=row["id"])
        return None
