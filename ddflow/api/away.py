"""`ddflow away`: plan, ask for, open, end and show an away window (AWY-window).

Nothing here opens a window by itself: `open` files a question, and only the operator's answer to it,
found in the chat transcript, opens (`services/away/window`)."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..core import schedule as S
from ..services.away import window as AW
from ._base import _load

KIND = "away"


def _hours(text: str) -> float:
    """`8h`, `90m` or a plain number of hours."""
    unit = {"h": 1.0, "m": 1 / 60}.get(text.strip()[-1:].lower())
    try:
        return float(text.strip()[:-1] if unit else text) * (unit or 1.0)
    except ValueError:
        raise AW.PlanError(f"{text!r} is no length: write 8h, or 90m") from None


def _build(cfg, now: float, words: dict[str, Any]) -> dict[str, Any]:
    given = {k: v for k, v in words.items() if v and k != "length"}
    if length := words.get("length"):
        given["hours"] = _hours(str(length))
    # deferred: the api package is loaded by every command, a plan is made by two
    plans = importlib.import_module("ddflow.services.away.plan")
    return plans.build(cfg, now=now, **given)


def _rules_text(plan: dict[str, Any]) -> list[str]:
    return [
        f"  {rule} ({AW.ARMABLE[rule]}): at most {cap} for the same item and target"
        for rule, cap in plan["rules"].items()
    ]


def _plan_text(cfg, state, plan: dict[str, Any], now: float) -> list[str]:
    ready = len(S.plan(state, cfg, now=now).ready)
    return [
        f"window : {AW.when_text(plan)}"
        + (AW.nights_text(plan["repeat"]) if plan["repeat"] else ""),
        f"profile: {plan['profile']}, which lets agents do without asking you:",
        *_rules_text(plan),
        "never  : skip a failed review, install, push, publish, start a stress test, a high-risk (T3) command",
        f"work   : {ready} item(s) are ready now",
        "not limited by the window yet: protected files (AWY-pool), cost (AWY-budget)",
        "DECIDE items wait for you: none is decided by its default (AWY-provisional)",
        "requests no rule answers wait for you, as always",
    ]


def away_plan(repo: Path, *, agent: str = "", **words: Any) -> O.Outcome:
    """What `open` would ask for. Writes nothing."""
    _log, cfg, st = _load(repo, agent)
    now = CLOCK.wall()
    try:
        plan = _build(cfg, now, words)
    except AW.PlanError as exc:
        return O.failed(KIND, str(exc))
    lines = _plan_text(cfg, st, plan, now)
    if not cfg.away.enabled:
        lines.append("switched off: `ddflow config away.enabled true` (the operator) comes first")
    return O.ok(KIND, plan=plan, question=AW.question_text(plan), text="\n".join(lines))


def away_open(repo: Path, *, approval: str = "", agent: str = "", **words: Any) -> O.Outcome:
    """Without ``approval``: file the question. With the id of an answered one: open the window."""
    log, cfg, _st = _load(repo, agent)
    if not cfg.away.enabled:
        return O.refused(
            KIND,
            "away windows are switched off: the operator turns them on with "
            "`ddflow config away.enabled true` (add --local for this machine)",
        )
    if approval:
        try:
            w = AW.open_with(log, cfg, approval)
        except AW.NotOpened as exc:
            return O.refused(KIND, str(exc), id=approval)
        return O.ok(
            KIND, id=approval, plan=w.plan, text=f"away window opened: {AW.when_text(w.plan)}"
        )
    now = CLOCK.wall()
    try:
        asked = AW.ask(log, cfg, _build(cfg, now, words), now=now)
    except (AW.PlanError, AW.NotOpened) as exc:
        return O.failed(KIND, str(exc))
    except AW.Q.AskRefused as exc:
        return O.refused(KIND, str(exc))
    word = "is asked" if asked.new else "was already asked"
    return O.refused(
        KIND,
        f"not open yet: only the operator's answer in the agent's chat opens a window (one given at a "
        f"terminal keeps no record to check). The question {word}: {asked.id}. Put it to them with "
        f"`ddflow approvals ask {asked.id}`, record the answer with `ddflow approvals attest "
        f"{asked.id}`, then run `ddflow away open --approval {asked.id}`",
        id=asked.id,
    )


def away_end(repo: Path, *, why: str = "", agent: str = "") -> O.Outcome:
    """End the window, now and for its coming nights. Anybody may."""
    log, cfg, st = _load(repo, agent)
    w = AW.current(st, cfg)
    if not AW.asked_for(st):
        return O.nothing(KIND, "no away window was opened: nothing to end")
    AW.close(log, why=why)
    what = (
        f"away window ended ({AW.when_text(w.plan)})"
        if w
        else "no window was open; an answer given before now opens none any more"
    )
    return O.ok(
        KIND,
        id=w.ask if w else "",
        text=f"{what}: no rule answers through it. Work that agents hold goes on; to stop it, "
        "`ddflow stop` in each lane (a drain mode is DX-drain-mode).",
    )


def away_status(repo: Path, *, agent: str = "") -> O.Outcome:
    """The window in force or the next one, what it gave so far, and what is ignored."""
    _log, cfg, st = _load(repo, agent)
    now = CLOCK.wall()
    w = AW.current(st, cfg)
    given: dict[str, int] = {}
    for row in AW.uses(st, w) if w else []:
        rule = row["answered_by"].removeprefix("policy:")
        given[rule] = given.get(rule, 0) + 1
    is_open = AW.active(st, cfg, now) is not None
    lines = AW.notes(st, cfg, now) or ["no away window is open or coming"]
    if not cfg.away.enabled:
        lines.append("away windows are switched off ([away].enabled = false)")
    elif w is not None and AW.span(w.plan, now) is not None:
        lines += [f"{line}, {given.get(line.split()[0], 0)} used" for line in _rules_text(w.plan)]
        lines.append(f"opened by {w.by} via {w.via} (level L{w.level}), question {w.ask}")
    return O.ok(
        KIND, open=is_open, plan=w.plan if w else None, uses=given, id=w.ask if w else "",
        text="\n".join(lines),
    )  # fmt: skip


def away(repo: Path, op: str = "status", *, agent: str = "", **a: Any) -> O.Outcome:
    """The one MCP action: ``op`` is plan, open, end or status."""
    words = {k: a.get(k) or "" for k in ("start", "until", "length", "days", "profile")}
    if op == "plan":
        return away_plan(repo, agent=agent, **words)
    if op == "open":
        return away_open(repo, approval=a.get("approval") or "", agent=agent, **words)
    if op == "end":
        return away_end(repo, why=a.get("why") or "", agent=agent)
    if op != "status":
        return O.failed(KIND, f"no such action {op!r}: plan, open, end or status")
    return away_status(repo, agent=agent)
