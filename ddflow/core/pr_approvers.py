"""Whose approval of a pull request counts as a person's. PURE.

`pr sync` merges under ``[flow].pr_merge = "on_approval"`` only on a PERSON's approval
(D-claude-ship-answers-2026-11-24 (5): a bot or lane approval never counts as the
operator's). The forge's one-word "approved" does not say who: Claude Approvals, Copilot
or any app with review rights can post an approving review, and so can the login ddflow's
own forge CLI acts as (a lane that ran ``gh pr review --approve``). So the adapters carry
each approver's login and kind on `PRInfo`, and this module decides which of them count.

Never counted: a bot (the forge says so, or the login ends ``[bot]``, or it is a GitLab
project/group bot user); the request's author; the login the forge CLI acts as. Login
comparison is case-insensitive (GitHub and GitLab logins are). ``allowed`` (the
``[flow].pr_approvers`` knob) narrows further: empty means any remaining login.
A forge that could not say who approved (``known`` false) counts nobody -- never guessed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from .clock import parse_ts

BOT, USER = "bot", "user"
#: The kinds an approver may carry; anything else a forge reports is read as "user"
#: only after the bot checks below, which look at the login as well.
KINDS = (BOT, USER)

#: GitLab's bot users: project and group access-token bots are named
#: ``project_<id>_bot_<hex>`` / ``group_<id>_bot_<hex>``; GitHub Apps acting through REST
#: carry the ``[bot]`` suffix.
_BOT_LOGIN = re.compile(r"(\[bot\]$)|(^(project|group)_\d+_bot(_[0-9a-f]+)?$)", re.IGNORECASE)


def is_bot(login: str, kind: str = USER) -> bool:
    """True for a bot account, by the forge's word or by the login's shape."""
    return kind == BOT or bool(_BOT_LOGIN.search(login.strip()))


@dataclass(frozen=True)
class Verdict:
    """Which approvals count: ``counted`` logins, and each ignored one with why."""

    counted: tuple[str, ...]
    ignored: tuple[tuple[str, str], ...]
    reason: str  # "" when at least one approval counts

    @property
    def ok(self) -> bool:
        return bool(self.counted)

    @property
    def bots(self) -> tuple[str, ...]:
        return tuple(login for login, why in self.ignored if why == "bot")


def judge(
    approvals: Iterable[tuple[str, ...]],
    *,
    author: str,
    viewer: str,
    allowed: Iterable[str] = (),
    known: bool = True,
    head_at: str = "",
    note: str = "",
) -> Verdict:
    """Decide which ``(login, kind[, at])`` approvals are a person's approval of the request.

    ``head_at``: when the current head was pushed, for a forge that dates approvals instead
    of tying them to a commit (GitLab); an approval then counts only when its ``at`` is no
    older -- an undated or older one is never counted, and never voids another person's.
    ``note``: the adapter's word for why the approvers are unknown."""
    if not known:
        why = "the forge could not say who approved, so no approval counts"
        return Verdict((), (), f"{why} ({note})" if note else why)
    allow = {a.strip().lower() for a in allowed if a.strip()}
    me = {x.strip().lower() for x in (author, viewer) if x and x.strip()}
    counted: list[str] = []
    ignored: list[tuple[str, str]] = []
    for login, kind, *rest in approvals:
        low = login.strip().lower()
        stale = _not_current(rest[0] if rest else "", head_at)
        if not low:
            ignored.append((login, "no login"))
        elif is_bot(login, kind):
            ignored.append((login, "bot"))
        elif low == author.strip().lower():
            ignored.append((login, "author"))
        elif low in me:
            ignored.append((login, "own login"))
        elif allow and low not in allow:
            ignored.append((login, "not on [flow].pr_approvers"))
        elif stale:
            ignored.append((login, stale))
        elif login not in counted:
            counted.append(login)
    return Verdict(tuple(counted), tuple(ignored), "" if counted else _why(ignored))


def _not_current(at: str, head_at: str) -> str:
    """Why an approval given at ``at`` is not of the head pushed at ``head_at`` ("" when it
    is, or when the forge ties approvals to a commit and ``head_at`` is empty)."""
    if not head_at:
        return ""
    try:
        return "approval of an older head" if parse_ts(at) < parse_ts(head_at) else ""
    except (ValueError, TypeError):
        return "approval of the current head not datable"


def _why(ignored: list[tuple[str, str]]) -> str:
    if not ignored:
        return "no approval of the current head names an approver"
    whys = {why for _, why in ignored}
    names = ", ".join(f"{login} ({why})" for login, why in ignored)
    if whys == {"bot"}:
        return f"approved by a bot only ({names}); a bot approval never counts as a person's"
    return f"no approval counts as a person's: {names}"
