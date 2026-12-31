"""Whether a person has said no to an act, read from the folded asks. Pure: nothing is written."""

from __future__ import annotations

from typing import Any

from ...core.handlers.asks import ANSWERED, APPROVED, asks_of
from ...core.records import State


def _act(subject: str) -> tuple[str, str, set[str]] | None:
    """(verb, item, targets) of a command ask's subject `cmd:<verb>:<item>:<target>`
    (`canon.Canon.subject`); a list of gates is each of them."""
    kind, _, rest = subject.partition(":")
    verb, _, rest = rest.partition(":")
    item, sep, target = rest.partition(":")
    if kind != "cmd" or not sep:
        return None
    # undo `Canon.subject`'s two escapes (no url parser: the core imports no network module)
    verb, item, target = (p.replace("%3A", ":").replace("%25", "%") for p in (verb, item, target))
    return verb, item, set(target.split(","))


def denial(state: State, subject: str) -> dict[str, Any] | None:
    """The request by which a person's latest word on the act ``subject`` names is no: denied, or
    an approval revoked. None when they never said, or approved it since. The act is the verb,
    item and target, whatever state of the tree or arguments the request was of; where the target
    lists gates, a no to any one of them holds. No standing rule answers such an act
    (B-retry-rule-approves-after-operator-denied)."""
    want = _act(subject)
    if want is None:
        return None
    latest: dict[str, tuple[str, bool, dict[str, Any]]] = {}
    for row in asks_of(state).values():
        if row.get("revoked_by"):
            at, no = row.get("revoked_at", ""), True
        elif row["state"] == ANSWERED and row["human"]:
            at, no = row["answered_at"], row["outcome"] != APPROVED
        else:
            continue
        act = _act(row["subject"])
        if act is None or act[:2] != want[:2]:
            continue
        for target in act[2] & want[2]:
            if target not in latest or at >= latest[target][0]:
                latest[target] = (at, no, row)
    said_no = [(at, row) for at, no, row in latest.values() if no]
    return max(said_no, key=lambda said: said[0])[1] if said_no else None
