"""The away window: asked for, answered by the operator, recorded, and in force from its start to its
end (AWY-window).

An agent may ask (`ask`); only the operator's answer opens (`open_with`). `away.opened` is no proof of
anything: it names a question, and it counts only while that question holds up (`_problem`): its text
is the one ddflow writes for the plan it carries, the answer to exactly it is in the chat transcript
the harness wrote, and the plan is one ddflow could have built. A terminal answer keeps no such record,
so it opens nothing. What does not hold up is ignored, and doctor names it.

The newest answer is THE window: it replaces an earlier one for good. Closing needs no proof, because
it can only take away. Pure over the state, the config and the clock, but for that transcript."""

from __future__ import annotations

import importlib
import json
import math
from dataclasses import dataclass
from datetime import timedelta, tzinfo
from typing import Any

from ...config import Config
from ...config_sections.away import HOURS_CEILING
from ...core import clock
from ...core.handlers.asks import ANSWERED, PENDING, asks_of, status
from ...core.handlers.away import CLOSED, OPENED, away_of
from ..approvals import policy as PO
from ..approvals import question as Q
from ..approvals import window_choice as WC
from ..ask import engine as E
from ..logview import log_view, view_state
from . import times as TM

OPEN_IT, KEEP_SHUT = "Open the window", "Do not open it"
#: The only rules a window may arm, each with the one gated command it answers. Whatever a plan, a
#: profile or a setting says, nothing else is armed: not a skip of a failed review, not a high-risk (T3)
#: act, not an install, a push, a publication or a stress test. A rule written later is not in here
#: until somebody puts it here.
ARMABLE = {
    "pins_regenerate": "pins.regenerate",
    "claim_unavailable": "claim.force",
    "review_delta_triaged": "review.force",
    "accept_baseline_red": "approve.partial",
    "complete_unavailable": "complete.force",
}
_KEY = "away:"
_RETRY_S = timedelta(minutes=10).total_seconds()
_SHAPE = {"v", "asked", "zone", "profile", "start", "end", "rules", "repeat"}
_NIGHTS = {"days", "from", "until", "last"}


class PlanError(ValueError):
    """The words do not make a window; the message says which."""


class NotOpened(ValueError):
    """The window was not opened; the message says why and what to do."""


@dataclass(frozen=True)
class Window:
    """A window the operator opened, as it holds up now."""

    ask: str
    plan: dict[str, Any]
    #: When the answer was given, and by whom and how.
    answered: float
    by: str
    via: str
    level: int


def zones() -> Any:
    """`services.schedule_spec`, loaded when a time is read: every command that knows an approval loads
    this module, and few read a window's times."""
    return importlib.import_module("ddflow.services.schedule_spec")


def _zone(plan: dict[str, Any]) -> tzinfo:
    zone = zones().zone(plan["zone"])
    if zone is None:
        raise ValueError(f"no such time zone here: {plan['zone']!r}")
    return zone


def span(plan: dict[str, Any], now: float) -> tuple[float, float] | None:
    """The start and end of the window at ``now``, else of the next one; None when none is left."""
    start, end = clock.epoch(plan["start"]), clock.epoch(plan["end"])
    rep = plan["repeat"]
    if rep is None:
        return (start, end) if now < end else None
    opens, until = TM.clock_time(rep["from"]), TM.clock_time(rep["until"])
    assert opens and until  # `plan_problem` read them
    last = clock.parse_date(rep["last"])
    return TM.next_night(now, opens, until, rep["days"], last, _zone(plan), since=start)


def limit_s(cfg: Config) -> float:
    """The longest a window may be: the setting, never past the ceiling written in the code."""
    return min(cfg.away.max_hours, HOURS_CEILING) * TM.HOUR_S


def armable(rule: str) -> bool:
    return rule in ARMABLE and rule in PO.RULES and PO.RULES[rule].verb == ARMABLE[rule]


def _rules_problem(rules: Any) -> str:
    if not isinstance(rules, dict) or not rules:
        return "it names no rule"
    for rule, cap in rules.items():
        if not armable(rule):
            return f"a window never arms {rule!r}"
        if type(cap) is not int or cap < 1:
            return f"the limit of {rule!r} is no number of times"
    return ""


def _nights_problem(rep: Any, start: float, zone: tzinfo, most: float) -> str:
    if rep is None:
        return ""
    if set(rep) != _NIGHTS or rep["days"] != TM.day_names(",".join(rep["days"])):
        return "its nights are not readable"
    if not (TM.clock_time(rep["from"]) and TM.clock_time(rep["until"])):
        return "its nights have no clock times"
    nights = (clock.parse_date(rep["last"]) - TM.day_of(start, zone)).days
    if not 0 <= nights <= most:
        return f"it repeats for more than [away].repeat_max_days = {most:g} days"
    return ""


def _shape_problem(plan: Any, longest: float, days: float) -> str:
    """Why ``plan`` is none ddflow builds under these two limits (seconds, days), or ""."""
    try:
        if set(plan) != _SHAPE or plan["v"] != 1:
            return "it is not a plan this ddflow writes"
        zone = _zone(plan)
        start, end = (clock.parse_ts(plan[k], naive="refuse").timestamp() for k in ("start", "end"))
        if not start < end:
            return "it ends before it starts"
        if end - start > longest:
            return (
                f"it is longer than {longest / TM.HOUR_S:g} h: [away].max_hours, "
                f"at most {HOURS_CEILING}"
            )
        return _rules_problem(plan["rules"]) or _nights_problem(plan["repeat"], start, zone, days)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        return f"it cannot be read ({type(exc).__name__}: {exc})"


def plan_problem(plan: Any, cfg: Config) -> str:
    """Why ``plan`` is none ddflow would open, or "". Asked when it is built and at every use, so a
    plan written by hand and a limit tightened since are both caught."""
    return _shape_problem(plan, limit_s(cfg), cfg.away.repeat_max_days)


def nights_text(rep: dict[str, Any]) -> str:
    days = "every day" if rep["days"] == list(TM.DAYS) else "every " + ", ".join(rep["days"])
    return f" Then again {days} from {rep['from']} to {rep['until']}, last on {rep['last']}."


def when_text(plan: dict[str, Any], at: tuple[float, float] | None = None) -> str:
    """`from Wed 2026-12-30 22:00 to Thu 2026-12-31 07:30 (Europe/Sofia time)`."""
    start, end = at or (clock.epoch(plan["start"]), clock.epoch(plan["end"]))
    zone = _zone(plan)
    return f"from {TM.shown(start, zone)} to {TM.shown(end, zone)} ({plan['zone']} time)"


def shown_at(plan: dict[str, Any], at: float) -> str:
    """``at`` in the zone of ``plan``, with the zone's name."""
    return f"{TM.shown(at, _zone(plan))} {plan['zone']}"


def question_text(plan: dict[str, Any]) -> str:
    """What the operator is asked. Written from the plan alone, so an answer to any other words is no
    answer to this plan."""
    may = "; ".join(
        f"{WC.ALLOWS[rule].format(runs='', delta_rounds=cap)} ({PO.RULES[rule].verb}), at most "
        f"{cap} time{'s' * (cap != 1)} for the same item and target"
        for rule, cap in sorted(plan["rules"].items())
    )
    nights = nights_text(plan["repeat"]) if plan["repeat"] else ""
    return Q.flat(
        f"Open an away window {when_text(plan)}?{nights} While it is open, every agent in this "
        f"project may do these without asking you: {may}. It never allows skipping a failed review, "
        "installs, pushes, publishing, stress tests or a high-risk command: those still wait for "
        "you. Each use is listed in `ddflow approvals log`. This replaces a window you opened "
        "earlier. To end it at any time: `ddflow away end`."
    )


def _key(plan: dict[str, Any]) -> str:
    return _KEY + json.dumps(plan, sort_keys=True, separators=(",", ":"))


def plan_of(row: dict[str, Any]) -> Any:
    """The plan a question carries, None when it carries none."""
    key = Q.record_of(row).get("key") if row["type"] == E.QUESTION else None
    if not isinstance(key, str) or not key.startswith(_KEY):
        return None
    try:
        return json.loads(key[len(_KEY) :])
    except ValueError:
        return None


def _same_window(old: Any, new: dict[str, Any], now: float) -> bool:
    """Is ``new`` what ``old`` already asks for? Two that start at once differ by the time between the
    calls: they agree on their end, or a retry minutes later on their length. Later than that "8 h
    from now" is another window, and the old question would open one that is half over."""
    if not isinstance(old, dict) or set(old) != _SHAPE:
        return False
    if any(old[k] != new[k] for k in _SHAPE - {"asked", "start", "end"}):
        return False
    begins, ends = ([clock.epoch(p[k]) for p in (old, new)] for k in ("start", "end"))
    if ends[0] <= now:
        return False  # an answer to it would open a window that is over
    if begins[0] == begins[1]:
        return ends[0] == ends[1]
    lengths = [e - b for b, e in zip(begins, ends, strict=True)]
    retry = lengths[0] == lengths[1] and begins[1] - begins[0] <= _RETRY_S
    return max(begins) <= now and (ends[0] == ends[1] or retry)


def ask(log, cfg: Config, plan: dict[str, Any], *, now: float) -> Q.Filed:
    """Put ``plan`` to the operator. The same plan asked again while it waits is the same question."""
    if why := plan_problem(plan, cfg):
        raise NotOpened(f"this window cannot be opened: {why}")
    for row in asks_of(view_state(log)).values():
        if row["requested_by"] == log.agent_id and status(row, now) == PENDING:
            if _same_window(plan_of(row), plan, now):
                return Q.Filed(row["id"], False, PENDING)
    return Q.file(
        log, cfg, agent=log.agent_id, text=question_text(plan), options=[OPEN_IT, KEEP_SHUT],
        key=_key(plan), now=now,
    )  # fmt: skip


def _answer_problem(row: dict[str, Any] | None, cfg: Config) -> str:
    """Why ``row`` is not the operator's proven `Open the window` to the plan it carries, or ""."""
    plan = plan_of(row) if row is not None else None
    if row is None or plan is None:
        return "it names no question about an away window"
    if row["state"] != ANSWERED:
        return f"{row['id']} is {row['state']}, not answered"
    if why := plan_problem(plan, cfg):
        return f"its plan is not one ddflow opens: {why}"
    asked = Q.record_of(row)
    if (
        asked.get("text") != question_text(plan)
        or row["text"] != f"Agent {row['requested_by']} asks: {asked['text']}"
        or [str(o) for o in row["options"]] != [OPEN_IT, KEEP_SHUT]
        or row["digest"] != E.digest_of(row["canon"])
        or row["answered_digest"] != row["digest"]
    ):
        return f"{row['id']} did not ask the operator for the window it carries"
    if row["outcome"] != OPEN_IT:
        return f"the operator answered {row['id']}: {row['outcome']!r}"
    if row["via"] not in Q.PROVING_CHANNELS:
        return (
            f"{row['id']} was answered via {row['via']!r}, which keeps no record of the answer: only "
            "an answer in the agent's chat opens a window"
        )
    return Q.unproven(row, cfg)


def _window(state, cfg: Config, ask_id: str, closed_at: float) -> Window | str:
    row = asks_of(state).get(ask_id)
    answered = clock.epoch(row["answered_at"]) if row is not None else 0.0
    if row is not None and row["state"] == ANSWERED and answered <= closed_at:
        return f"{ask_id} was answered before the window was ended"  # before its proof is read
    if why := _answer_problem(row, cfg):
        return why
    assert row is not None
    return Window(
        ask_id, plan_of(row), answered, row["answered_by"], row["via"], E.verified_level(row, cfg)
    )


def _closed_at(state, at: float) -> float:
    ends = (clock.epoch(r["at"]) for r in away_of(state)["closed"])
    return max((t for t in ends if t <= at), default=0.0)


def _records(state, at: float) -> list[str]:
    """The questions `away.opened` named by ``at``, the newest answer first."""
    asks = asks_of(state)
    named = {r["ask"] for r in away_of(state)["opened"] if clock.epoch(r["at"]) <= at}
    when = {a: clock.epoch(asks[a]["answered_at"]) if a in asks else 0.0 for a in named}
    return sorted(named, key=lambda a: (when[a], a), reverse=True)


def current(state, cfg: Config, *, at: float = math.inf) -> Window | None:
    """The window the operator opened last (by ``at``), whether or not it is in force now. None when
    there is none, it was ended, or it does not hold up (any more). An older window never takes its
    place: else losing the proof of a narrow one would bring back the wide one it replaced."""
    for ask_id in _records(state, at):
        row = asks_of(state).get(ask_id)
        if row is None or row["state"] != ANSWERED or plan_of(row) is None:
            continue  # no answer about a window at all: a made-up record hides none
        found = _window(state, cfg, ask_id, _closed_at(state, at))
        return found if isinstance(found, Window) else None
    return None


def active(state, cfg: Config, now: float, *, at: float = math.inf) -> tuple[Window, float] | None:
    """The window in force at ``now`` with its end, or None."""
    if not cfg.away.enabled:
        return None
    w = current(state, cfg, at=at)
    times = span(w.plan, now) if w is not None else None
    if w is None or times is None or not max(times[0], w.answered) <= now < times[1]:
        return None
    return w, times[1]


def armed(state, cfg: Config, verb: str, now: float) -> tuple[dict[str, int], float]:
    """The rules the window arms for ``verb`` at ``now`` with how often each may answer the same item
    and target, and the instant from which uses count (the operator's answer)."""
    found = active(state, cfg, now) if verb in ARMABLE.values() else None
    if found is None:
        return {}, 0.0
    w, _end = found
    rules = {r: n for r, n in w.plan["rules"].items() if ARMABLE[r] == verb}
    return rules, w.answered


def switched_on(state, cfg: Config, rule: str) -> bool:
    """Is ``rule`` on at all, for a refusal that says why it did not answer: named by the settings with
    its command, or by the window in force (never without ``state``)."""
    verb = PO.RULES[rule].verb
    if rule in cfg.approvals.policy and verb in cfg.approvals.standing_verbs:
        return True
    return state is not None and rule in armed(state, cfg, verb, clock.now_utc().timestamp())[0]


def open_with(log, cfg: Config, ask_id: str) -> Window:
    """Record the window that the operator's answer to ``ask_id`` opens. Raises `NotOpened`."""
    if not cfg.away.enabled:
        raise NotOpened("away windows are switched off ([away].enabled)")

    def read() -> tuple[Window | str, bool]:
        state = view_state(log)
        known = any(r["ask"] == ask_id for r in away_of(state)["opened"])
        return _window(state, cfg, ask_id, _closed_at(state, math.inf)), known

    with log_view(), log.decide_then_append(read) as (found, known):
        if isinstance(found, str):
            raise NotOpened(f"no window was opened: {found}")
        if not known:  # saying it again changes nothing
            p = found.plan
            log.append(
                OPENED,
                ask_id,
                {
                    "ask": ask_id, "by": found.by, "via": found.via, "level": found.level,
                    "profile": p["profile"], "start": p["start"], "end": p["end"],
                    "rules": [f"{r}={n}" for r, n in sorted(p["rules"].items())],
                },
            )  # fmt: skip
    return found


def asked_for(state) -> bool:
    """Was a window ever asked for? Its answer may open one until windows are ended."""
    return any(plan_of(r) is not None for r in asks_of(state).values())


def close(log, *, why: str = "") -> None:
    """End every window opened so far. Anybody may: it can only take away."""
    log.append(CLOSED, "away", {"by": log.agent_id, "why": Q.flat(why)})


def _over(state, ask_id: str, now: float) -> bool:
    """Is the window ``ask_id`` asked for past its last end? Its transcript may be gone by then, and the
    limits it was opened under may have been lowered since: neither matters any more."""
    row = asks_of(state).get(ask_id)
    plan = plan_of(row) if row is not None else None
    readable = not _shape_problem(plan, HOURS_CEILING * TM.HOUR_S, math.inf)
    return readable and span(plan, now) is None


def _rejected(state, cfg: Config, now: float) -> list[str]:
    """What `away.opened` claims, could still matter, and no answer of the operator's shows."""
    out = []
    ended = _closed_at(state, math.inf)
    for r in away_of(state)["opened"]:
        if clock.epoch(r["at"]) <= ended or _over(state, r["ask"], now):
            continue
        if isinstance(found := _window(state, cfg, r["ask"], ended), str):
            out.append(
                f"an away window recorded by {r['agent']} is ignored: {found} (written by hand?)"
            )
    return out


def lines(state, cfg: Config, now: float) -> list[str]:
    """The window in force, or the next one, in one line for doctor, `approvals log` and the brief."""
    w = current(state, cfg) if cfg.away.enabled else None
    times = span(w.plan, now) if w is not None else None
    if w is None or times is None:
        return []
    word = "open" if max(times[0], w.answered) <= now else "opens"
    rep = w.plan["repeat"]
    nights = f"{nights_text(rep).rstrip('.')};" if rep else ";"
    return [
        f"away window {word} {when_text(w.plan, times)},{nights} "
        f"{len(uses(state, w))} automatic approval(s); end it: `ddflow away end`"
    ]


def uses(state, w: Window) -> list[dict[str, Any]]:
    """The approvals the window's rules gave since the operator opened it."""
    return [
        r
        for r in asks_of(state).values()
        if r["policy"]
        and r["answered_by"].removeprefix("policy:") in w.plan["rules"]
        and clock.epoch(r["answered_at"]) >= w.answered
    ]


def notes(state, cfg: Config, now: float) -> list[str]:
    """What doctor says of the away window: what is in force, and what is ignored."""
    return [*lines(state, cfg, now), *_rejected(state, cfg, now)]
