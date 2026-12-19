"""Actor-neutral dispatch context, harness facts and bounded prompt data."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...core import provenance as PV

ACTION_SCHEMA = "dispatch_action@2"
ACTOR = {
    "kind": "control_session",
    "native_session_resume": "not_assumed",
    "daemon_scheduling": "not_assumed",
}


def _command_text(cli: str | list[str] | tuple[str, ...]) -> str:
    """Render an operator-executable call without stringifying an argv list."""
    if isinstance(cli, (list, tuple)):
        return shlex.join(cli)
    return cli


def _call(cli: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"cli": cli, "mcp": {"tool": tool, "arguments": arguments}}


def _target(cli: str, arguments: dict[str, Any], controller: str, repo: Path | str | None):
    if controller:
        cli += f" --agent {shlex.quote(controller)}"
        arguments["as_agent"] = controller
    if repo:
        cli += f" --repo {shlex.quote(str(repo))}"
    return cli


def _action_id(verb: str, lane: str, item: str) -> str:
    return f"{verb}:{lane}:{item}" if lane else f"{verb}:{item}"


def _has_approval_identity(approval: Any) -> bool:
    return isinstance(approval, dict) and all(
        approval.get(key) for key in ("id", "digest", "expires_at")
    )


def _incomplete_approval(ident, item, lane, controller, repo, deadline_at):
    detail = "The pending approval lacks a complete identity. Inspect the operator queue."
    args: dict[str, Any] = {}
    cli = _target("ddflow digest", args, controller, repo)
    return {
        "schema": ACTION_SCHEMA,
        "id": ident,
        "verb": "approve-relay",
        "mode": "ask",
        "state": "operator_unavailable",
        "item": item,
        "lane": lane,
        "owner": "operator",
        "why": detail,
        "question": detail,
        "blocker": {"kind": "approval_identity", "detail": detail},
        "evidence": [{"kind": "orchestrator.monitor", "detail": detail}],
        "deadline_at": deadline_at,
        "attempt_budget": 0,
        "actor": dict(ACTOR),
        "next_call": _call(cli, "ddflow_digest", args),
    }


def _adoptable(owner: str) -> bool:
    return not owner or owner in {"unowned", "orphan"} or owner.startswith("adoptable:")


def _self_control(controller: str, owner: str, lane: str) -> bool:
    """A matching name without an owner record is self only with genuinely no owner."""
    return controller == owner or (not owner and lane == controller)


def _needs_adoption(controller: str, lane: str, owner: str) -> bool:
    return _adoptable(owner) and bool(owner or lane != controller)


@dataclass(frozen=True)
class Rest:
    """The lane/launch/controller state around one monitor action list."""

    moves: list[Any] = field(default_factory=list)
    lanes: dict[str, Any] = field(default_factory=dict)
    launches: dict[str, dict[str, Any]] = field(default_factory=dict)
    owners: dict[str, str] = field(default_factory=dict)
    epochs: dict[str, int] = field(default_factory=dict)
    launches_remaining: int | None = None
    next_in_s: int = 240
    paused: bool = False
    killed: bool = False
    send_max_chars: int = 4000
    resumes_remaining: dict[str, int] = field(default_factory=dict)


def _lane_facts(lanes: dict[str, Any], lane: str) -> dict[str, Any]:
    row = lanes.get(lane) or {}
    if hasattr(row, "as_dict"):
        try:
            return dict(row.as_dict(0))
        except TypeError:
            return dict(row.as_dict())
    if hasattr(row, "__dict__"):
        return dict(row.__dict__)
    return dict(row)


def _wait_ask(
    action: dict[str, Any], *, kind: str, why: str, next_check_s: int, instruction: str
) -> dict[str, Any]:
    """Keep an exact operation as a bounded person-owned inspection question."""
    bounded = {
        **action,
        "mode": "ask",
        "state": "waiting_operator",
        "owner": "operator",
        "why": why,
        "blocker": {"kind": kind, "detail": why},
        "question": f"{why}. {instruction}: {action['next_call']['cli']}",
        "attempt_budget": 1,
        "retry_after_s": next_check_s,
    }
    bounded.pop("agent_action", None)
    return bounded


def _resume_ask(action: dict[str, Any], next_check_s: int) -> dict[str, Any]:
    """Make a resume person-only, preserving its exact operation and inspection budget."""
    return _wait_ask(
        action,
        kind="auto_resume_off",
        why=(
            f"{action.get('why') or 'resume pending work'}; "
            "lanes.auto_resume=off prevents automatic resume"
        ),
        next_check_s=next_check_s,
        instruction="Resume explicitly",
    )


def _resume_policy(cfg: Any, rest: Rest, action: dict[str, Any]) -> dict[str, Any]:
    """Apply the resume policy to advice that had no matching monitor row."""
    if cfg.lanes.auto_resume == "off":
        return _resume_ask(action, rest.next_in_s)
    cap = cfg.dispatch.resume_per_lane_h
    available = min(cap, rest.resumes_remaining.get(action["item"], cap))
    if action["mode"] != "auto" or available > 0:
        return action
    question = _wait_ask(
        action,
        kind="resume_budget",
        why=f"{action['why']}. No automatic resume attempts remain for this checkpoint",
        next_check_s=rest.next_in_s,
        instruction="Inspect before resuming",
    )
    question["attempt_budget"] = 0
    return question


def stop_path(repo: Path | str) -> Path:
    """The operator's hard stop, independent of configuration and harness."""
    return Path(repo) / ".ddflow" / "local" / "dispatch.stop"


def harness_capabilities(harness: Any = None) -> dict[str, str]:
    """Only capabilities the descriptor actually declares; unknown is ``unavailable``.

    In particular, native resumption is never inferred from a spawn/subagent capability.
    """

    if harness is None:
        return {
            "id": "generic",
            "delegate": "unavailable",
            "loop": "unavailable",
            "keepalive": "unavailable",
            "native_session_resume": "not_assumed",
            "daemon_scheduling": "not_assumed",
        }
    cap = getattr(harness, "capabilities", None)
    patterns = tuple(getattr(cap, "patterns", ()) or ()) if cap is not None else ()
    delegate = (
        "subagents"
        if cap is not None and not getattr(cap, "none", False) and "subagents" in patterns
        else "unavailable"
    )
    orch = getattr(harness, "orchestration", None)
    enabled = orch is not None and not getattr(orch, "none", False)
    return {
        "id": str(getattr(harness, "id", "generic") or "generic"),
        "delegate": delegate,
        "loop": str(getattr(orch, "loop", "") or "unavailable") if enabled else "unavailable",
        "keepalive": (
            str(getattr(orch, "keepalive", "") or "unavailable") if enabled else "unavailable"
        ),
        "native_session_resume": "not_assumed",
        "daemon_scheduling": "not_assumed",
    }


def bounded_send(text: str, *, event: Any = None, max_chars: int = 4000) -> dict[str, Any]:
    """A bounded prompt whose potentially agent-authored text remains fenced data."""

    maximum = max(0, int(max_chars))
    ident = str(getattr(event, "subject", "") or getattr(event, "id", "") or "dispatch")
    by = str(getattr(event, "agent", "") or "dispatch")
    raw = str(text or "")
    full = True

    def fenced(body: str) -> str:
        if full:
            return PV.fence("dispatch-send", ident, body, PV.Origin(PV.AGENT, by=by))
        # A tiny cap cannot carry the full event id/by. Keep those outside this payload in
        # `source`, but still return a complete, closing ddflow data fence, never raw text.
        return f'<ddflow-record origin="AGENT" lang="text">\n{PV.escape(body)}\n</ddflow-record>'

    if len(fenced("")) > maximum:
        full = False
    if not maximum or len(fenced("")) > maximum:
        return {
            "text": "",
            "chars": 0,
            "bounded": False,
            "truncated": True,
            "reason": "configured send cap is smaller than the provenance fence",
        }
    candidate = raw
    truncated = False
    if len(fenced(candidate)) > maximum:
        truncated = True
        # Escaping expands '<' and '&', so escaped excess cannot size an input slice.
        # Keep the largest fitting body with a bounded binary search instead of throwing it away.
        low, high = 0, len(raw)
        for _ in range(len(raw).bit_length() + 1):
            if low == high:
                break
            middle = (low + high + 1) // 2
            if len(fenced(raw[:middle])) <= maximum:
                low = middle
            else:
                high = middle - 1
        candidate = raw[:low]
    result = fenced(candidate)
    bounded = len(result) <= maximum
    return {
        "text": result,
        "chars": len(result),
        "bounded": bounded,
        "truncated": truncated or not bounded,
        **({"source": {"id": ident, "by": by}} if not full else {}),
    }


def _launch_budget_row(action: dict[str, Any], remaining: int | None) -> dict[str, Any]:
    blocked = (action.get("blocker") or {}).get("kind") == "launch_budget"
    if (
        action["verb"] != "refill"
        or remaining != 0
        or (action.get("state") != "actionable" and not blocked)
        or (action.get("state") == "actionable" and action.get("mode") == "off")
    ):
        return action
    detail = "dispatch.launches_per_h allowance is exhausted; no automatic refill may launch"
    bounded = {
        **action,
        "mode": "ask",
        "state": "waiting_operator",
        "owner": "operator",
        "attempt_budget": 0,
        "blocker": {"kind": "launch_budget", "detail": detail},
        "question": f"{detail}. To start it explicitly: {_command_text(action['next_call']['cli'])}",
    }
    bounded.pop("agent_action", None)
    return bounded


def _zero_cap(selected: dict[str, Any]) -> dict[str, Any]:
    result = {
        **selected,
        "mode": "ask",
        "state": "operator_unavailable",
        "owner": "operator",
        "blocker": {
            "kind": "action_budget",
            "detail": "dispatch.actions_max is zero; no automatic retry is running",
        },
        "question": (
            f"{selected['verb'].capitalize()} {selected['item']} manually: "
            f"{_command_text(selected['next_call']['cli'])}. dispatch.actions_max is zero."
        ),
    }
    # Preserve the exact question and tool-call, but never copy executable delegation.
    result.pop("agent_action", None)
    return result


def _wait_budget(relays: list[Any], explicit: list[Any], passive_budget: int) -> int:
    return 0 if relays or explicit else passive_budget


def _auto_select(
    cfg: Any, available: list[dict[str, Any]], cap: int, remaining: int | None
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    budget = cfg.dispatch.launches_per_h if remaining is None else remaining
    for action in available:
        if len(selected) >= cap:
            break
        if action["verb"] == "refill":
            if budget <= 0:
                continue
            budget -= 1
        selected.append(action)
    return selected
