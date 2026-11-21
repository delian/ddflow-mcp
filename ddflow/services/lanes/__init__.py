"""The lane ledger and advisor: a read-only projection of the event log.

A LANE is an agent identity that works this project. Everything here is a pure function of
the log (events, the state folded from them, the config and `now`): nothing is spawned or
killed, no daemon runs, and a stop whose reason the log does not record is reported as
unknown, never guessed. Modules: `states` (the vocabulary and the heartbeat rule),
`ledger` (events to lanes), `advise` (moves), `brief` (a lane's first prompt) and
`render` (plain text).
"""

from __future__ import annotations

from .advise import Move, advise
from .brief import lane_brief
from .ledger import Lane, build, find, remedy_for
from .recover_auto import AUTO_RESUME, EXPIRE, STAY, RecoverAuto
from .recover_auto import decide as recover_auto_decide
from .redraw import watch
from .render import render_advice, render_ended, render_ledger
from .roster import Roster, select_roster
from .safe import safe

__all__ = [
    "AUTO_RESUME",
    "EXPIRE",
    "STAY",
    "Lane",
    "Move",
    "RecoverAuto",
    "Roster",
    "advise",
    "build",
    "find",
    "lane_brief",
    "recover_auto_decide",
    "remedy_for",
    "render_advice",
    "render_ended",
    "render_ledger",
    "safe",
    "select_roster",
    "watch",
]
