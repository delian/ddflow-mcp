"""The dispatch hint: tell the master session when slots are free and what to start.

DX-dispatch-nudge. The SessionStart and UserPromptSubmit hooks call `for_hook`, which asks
`ddflow dispatch` (advise only) what could start now and answers one short line, `N slots
free; start: A, B`, a continuation, a person question, or "". It starts nothing. Ordinary
ready-start hints require a free slot and a ready item. `recover`/`resume` continuations can
appear without launch-template starts; actionable `complete`, pending person decisions (and
unavailable-work manual questions when no independent work exists) need no free slot. Any line still
needs a new fingerprint (kept in `.ddflow/local/dispatch-nudge.json`), and a CHANGED line waits
`[dispatch].nudge_cooldown_s`
after the last. `decide` is pure; `for_hook` never raises, so a failure here can never stand
between the operator and the session; a hint whose fingerprint cannot be saved (a read-only
`.ddflow/local`) is not shown, so it cannot repeat at every prompt.

Harness honesty: Stop and SubagentStop hooks cannot show the model anything in Claude Code
(not in `[hooks].inject`), so no hint rides them; the next prompt or session start carries it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...adapters import digest as DG
from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.fsio import atomic_write
from ...config import Config

#: Events whose hook output reaches the model and that carry the hint.
EVENTS = ("session_start", "prompt")
ELLIPSIS = "..."
#: What a failed plan, config read or state write can raise. A hint is optional, so any of
#: these ends in "" (the session goes on); a programming error of another type still surfaces.
_SOFT = (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError)


def state_path(repo: Path) -> Path:
    return Path(repo) / ".ddflow" / "local" / "dispatch-nudge.json"


def load_state(repo: Path) -> dict[str, Any]:
    try:
        d = json.loads(state_path(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def save_state(repo: Path, state: dict[str, Any]) -> None:
    p = state_path(repo)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(p, json.dumps(state, sort_keys=True), fsync=False)


def _line(free: int, ids: list[str], more: int, moves: list[dict]) -> str:
    text = f"{free} slot{'s' if free != 1 else ''} free; start: " + ", ".join(ids)
    if more:
        text += f" (+{more} more)"
    if moves:
        text += "; steer: " + ", ".join(f"{m.get('verb')} {m.get('lane')}" for m in moves[:3])
    return text


def _manual_refill(action: dict) -> bool:
    return action.get("verb") in {"fill", "refill"} and action.get("mode") == "ask"


def _auto_refill(action: dict) -> bool:
    return action.get("verb") in {"fill", "refill"} and (action.get("mode") or "auto") == "auto"


def _surfaced(action: dict, verb: str) -> bool:
    """An actionable row, or a resume that waits on the operator and must still be shown."""
    return action.get("state") == "actionable" or (
        verb == "resume" and action.get("state") == "waiting_operator"
    )


def _continuation(actions: list[dict], free: int) -> str:
    """The highest-value resume/question a bare launch plan would otherwise drop."""
    for a in actions:
        verb = str(a.get("verb") or "")
        if verb in {"recover", "resume", "complete"} and not _surfaced(a, verb):
            continue
        if verb not in {
            "question",
            "approve-relay",
            "recover",
            "resume",
            "complete",
        } and not _manual_refill(a):
            continue
        call = str((a.get("next_call") or {}).get("cli") or "")
        approval = a.get("approval") or {}
        if not call and not (verb in {"question", "approve-relay"} and approval):
            continue
        exact = (
            f"; approval {approval.get('id', '')}/{approval.get('digest', '')}"
            f"/{approval.get('expires_at', '')}"
            if verb in {"question", "approve-relay"} and approval
            else ""
        )
        detail = call or str(a.get("question") or "")
        spoken = "question" if verb == "approve-relay" or _manual_refill(a) else verb
        return (
            f"{spoken} {a.get('item', '')} [owner {a.get('owner', '')}; "
            f"deadline {a.get('deadline_at', '')}; budget {a.get('attempt_budget', '')}{exact}]: {detail}"
        )
    return ""


def _manual_question(actions: list[dict]) -> str:
    for a in actions:
        if a.get("state") == "operator_unavailable" and a.get("question"):
            return (
                f"question {a.get('item', '')} [owner {a.get('owner', '')}; "
                f"deadline {a.get('deadline_at', '')}; budget 0]: {a['question']}"
            )
    return ""


def _ready_ids(data: dict[str, Any], actions: list[dict]) -> list[str]:
    """Starts the bounded action rows actually permit, excluding same-item blocked recovery."""
    fills = [a for a in actions if a.get("verb") in {"fill", "refill"}]
    if fills:
        return [
            str(a["item"])
            for a in fills
            if _auto_refill(a) and a.get("state") == "actionable" and a.get("item")
        ]
    blocked = {
        str(a.get("item"))
        for a in actions
        if a.get("state") == "operator_unavailable"
        and a.get("verb") in {"recover", "resume", "fill", "refill", "question", "approve-relay"}
        and a.get("item")
    }
    # Legacy launch plans retain only starts not explicitly withheld by an action.
    return [
        str(r.get("item"))
        for r in data.get("starts") or []
        if r.get("item") and str(r.get("item")) not in blocked
    ]


def _work_text(data: dict[str, Any], free: int, max_items: int, actions: list[dict]) -> str:
    continuation = _continuation(actions, free)
    if continuation:
        return continuation
    ready = _ready_ids(data, actions)
    admitted_fill = any(_auto_refill(a) and a.get("state") == "actionable" for a in actions)
    if not ready or (free <= 0 and not admitted_fill):
        return _manual_question(actions)
    shown = ready[: max(1, min(free, max_items))]
    more = len(ready) - len(shown)
    if free <= 0 and admitted_fill:
        return f"start no-worktree: {', '.join(shown)}" + (f" (+{more} more)" if more else "")
    return _line(free, shown, more, data.get("moves") or [])


def _plan_text(data: dict[str, Any], free: int, max_items: int) -> str:
    actions = data.get("actions") or []
    question = _continuation(
        [a for a in actions if a.get("verb") in {"question", "approve-relay"} or _manual_refill(a)],
        free,
    )
    if question:
        work = _work_text(
            data,
            free,
            max_items,
            [
                a
                for a in actions
                if not (a.get("verb") in {"question", "approve-relay"} or _manual_refill(a))
            ],
        )
        return f"{question}; {work}" if work else question
    continuation = _continuation(actions, free)
    return continuation or _work_text(data, free, max_items, actions)


def _compact_operation(action: dict) -> str:
    cli = str((action.get("next_call") or {}).get("cli") or "")
    if not cli:
        return ""
    if action.get("state") == "operator_unavailable":
        text = (
            f"manual question {action.get('verb', 'action')} {action.get('item', '')} "
            f"[state=operator_unavailable, attempt_budget={action.get('attempt_budget', 0)}]: {cli}"
        )
    elif _manual_refill(action):
        text = (
            f"question {action.get('item', '')} "
            f"[owner={action.get('owner', 'operator')}; mode=ask]: {cli}"
        )
    else:
        text = f"{action.get('verb', 'action')} {action.get('item', '')}: {cli}"
    approval = action.get("approval") or {}
    if approval:
        text += f" [{approval['id']}/{approval['digest']}/{approval['expires_at']}]"
    return text


def _compact_hint(actions: list[dict], max_chars: int) -> str:
    ordered = [
        a for a in actions if a.get("verb") in {"question", "approve-relay"} or _manual_refill(a)
    ] + [
        a
        for a in actions
        if not (a.get("verb") in {"question", "approve-relay"} or _manual_refill(a))
    ]
    parts = [part for a in ordered if (part := _compact_operation(a))]
    if not parts:
        return ""
    complete = "; ".join(parts)
    if len(complete) <= max_chars:
        return complete
    return parts[0] if len(parts[0]) <= max_chars else ""


def _overlength_hint(data: dict[str, Any], free: int, max_items: int, max_chars: int) -> str:
    compact = _compact_hint(data.get("actions") or [], max_chars)
    if compact:
        return compact
    independent = _work_text(
        data,
        max(0, free),
        max_items,
        [a for a in data.get("actions") or [] if a.get("verb") in {"fill", "refill"}],
    )
    if independent and not independent.startswith(
        ("recover ", "resume ", "complete ", "question ")
    ):
        return independent
    return ""


def decide(
    data: dict[str, Any],
    state: dict[str, Any],
    now: float,
    *,
    cooldown_s: int = 1200,
    max_chars: int = 400,
    max_items: int = 5,
) -> tuple[str, dict[str, Any]]:
    """The hint for this dispatch plan and the state to keep: ("", state) when not to speak."""
    free = int(data.get("free") or 0)
    text = _plan_text(data, free, max_items)
    if not text:
        # Quiet: forget the last line so the same one, when it returns, is news again.
        return "", ({**state, "fp": ""} if state.get("fp") else state)
    typed = text.startswith(
        ("recover ", "resume ", "complete ", "question ", "approve-relay ", "manual question ")
    )
    if max_chars and typed and len(text) > max_chars:
        text = _overlength_hint(data, free, max_items, max_chars)
        if not text:
            # A suppressed operation is NOT a shown hint: keep the last-shown timestamp,
            # and let the next valid short route speak immediately without a blank cooldown.
            return "", ({**state, "fp": ""} if state.get("fp") else state)
    if max_chars and len(text) > max_chars:
        text = (
            text[:max_chars]
            if max_chars <= len(ELLIPSIS)
            else text[: max_chars - len(ELLIPSIS)] + ELLIPSIS
        )
    fp = DG.of_obj(text, length=16)
    if fp == state.get("fp"):
        return "", state
    last = state.get("at")
    # The cool-down runs from the last line SHOWN, so a quiet moment in between (which only
    # clears the fingerprint) does not reset it and let a flickering plan speak every prompt.
    if isinstance(last, (int, float)) and now - last < cooldown_s:
        return "", state
    return text, {"fp": fp, "at": now}


def for_hook(
    repo: Path,
    event: str,
    agent: str,
    *,
    plan: Callable[..., Any],
    cfg: Any = None,
    now: float | None = None,
) -> str:
    """The hint a hook should show for ``event``, or "". Never raises. ``plan`` is the
    dispatch planner (`ddflow.api.dispatch.dispatch`), passed in by the api layer that owns
    the call: a service may not import upward."""
    try:
        if event not in EVENTS:
            return ""
        if cfg is None:
            cfg = Config.load(repo)
        d = cfg.dispatch
        if not d.nudge:
            return ""
        out = plan(repo, mode="plan", agent=agent, briefs=False)
        if out.exit:
            return ""
        t = CLOCK.wall() if now is None else now
        state = load_state(repo)
        text, new = decide(
            out.data,
            state,
            t,
            cooldown_s=d.nudge_cooldown_s,
            max_chars=d.nudge_max_chars,
            max_items=d.nudge_max_items,
        )
        if new != state:
            try:
                save_state(repo, new)
            except OSError:
                return ""  # a hint that cannot be remembered would repeat at every prompt
        return text
    except _SOFT:
        return ""
