"""An away window from the operator's words: from when, until when, how often, and which profile.

The plan is a plain record with absolute times and the exact rules and limits. It is what the operator
is asked about and what holds afterwards: no setting changed later adds to it."""

from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

from ...config import Config
from ...core import clock
from .. import schedule_spec as ZN
from ..approvals import policy as PO
from . import times as TM
from . import window as AW

PROFILES = ("conservative", "standard")
_HOUR_S = 3600


class PlanError(ValueError):
    """The words do not make a window; the message says which."""


def rules_of(cfg: Config, profile: str) -> dict[str, int]:
    """The rules ``profile`` arms, each with its limit."""
    if profile not in PROFILES:
        raise PlanError(f"no profile {profile!r}: {' or '.join(PROFILES)}")
    named = list(getattr(cfg.away, profile))
    for rule in named:
        if rule not in PO.RULES or PO.RULES[rule].verb not in AW.ARMABLE_VERBS:
            raise PlanError(f"[away].{profile} names {rule!r}, which no away window arms")
    if not named:
        raise PlanError(f"[away].{profile} names no rule: the window would allow nothing")
    return dict.fromkeys(named, cfg.away.max_uses)


def _clock(name: str, text: str) -> TM.HM:
    found = TM.clock_time(text)
    if found is None:
        raise PlanError(f"{name} {text!r} is no clock time: write HH:MM, such as 07:30")
    return found


def build(
    cfg: Config,
    *,
    now: float,
    start: str = "",
    until: str = "",
    hours: float | None = None,
    days: str = "",
    profile: str = "",
) -> dict[str, Any]:
    """The plan of a window from ``start`` (HH:MM; "" = now) until ``until`` (HH:MM) or for ``hours``,
    on ``days`` (`daily`, `mon,tue`; "" = once). What is not given is `[away]`'s."""
    start = start or cfg.away.start
    until = until or ("" if hours is not None else cfg.away.until)
    days = days or ",".join(cfg.away.days)
    if bool(until) == (hours is not None):
        raise PlanError("say when it ends: --until HH:MM or --for HOURS, one of them")
    if hours is not None and not (math.isfinite(hours) and hours > 0):
        raise PlanError(f"{hours} is no length in hours")
    name = cfg.away.timezone or ZN.machine_zone_name()
    zone = ZN.zone(name) if name else None
    if zone is None:
        raise PlanError(
            f"your time zone is not known ({name or 'this machine names none'}): set [away].timezone, "
            "such as Europe/Sofia"
        )
    opens = _clock("the start", start) if start else None
    ends = _clock("the end", until) if until else None
    repeat = None
    if days:
        named = TM.day_names(days)
        if named is None:
            raise PlanError(f"the days {days!r} are not readable: write daily, or mon,tue,fri")
        if opens is None or ends is None:
            raise PlanError(
                "a repeated window needs a start and an end: --from HH:MM --until HH:MM"
            )
        last = TM.day_of(now, zone) + timedelta(days=cfg.away.repeat_max_days)
        found = TM.next_night(now, opens, ends, named, last, zone, since=now)
        if found is None:
            raise PlanError(f"no such night comes before {last} ([away].repeat_max_days)")
        begins, finish = found
        repeat = {"days": named, "from": start, "until": until, "last": last.isoformat()}
    else:
        begins = TM.next_at(now, opens, zone, late=True) if opens else now
        finish = begins + hours * _HOUR_S if hours else 0.0
        if ends:
            finish = TM.next_at(begins, ends, zone, late=False)
    plan = {
        "v": 1,
        "asked": clock.iso_at(now),
        "zone": name,
        "profile": profile or cfg.away.profile,
        "start": clock.iso_at(begins),
        "end": clock.iso_at(finish),
        "rules": rules_of(cfg, profile or cfg.away.profile),
        "repeat": repeat,
    }
    if why := AW.plan_problem(plan, cfg):
        raise PlanError(f"no such window: {why}")
    return plan
