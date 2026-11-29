"""The actor-neutral ``dispatch@2`` action stream (AD-tick-contract).

The control session performs the returned calls; ddflow does not assume a daemon, a
harness-native session-resume primitive, a provider or a model. This module is pure:
all queue, lane and harness facts arrive as arguments and equal facts produce equal ids
and fingerprints. Only the API's locked tick audit has a side effect.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...adapters import digest as DG
from ...core import provenance as PV
from ...core.dispatch_action import VERBS

SCHEMA = "dispatch@2"
ACTION_SCHEMA = "dispatch_action@2"
AUTO = frozenset({"recover", "complete", "resume", "verify", "refill", "wait"})
ASK = frozenset(VERBS) - AUTO
ACTOR = {
    "kind": "control_session",
    "native_session_resume": "not_assumed",
    "daemon_scheduling": "not_assumed",
}


@dataclass(frozen=True)
class Rest:
    """The lane/launch/controller state around one monitor action list."""

    moves: list[Any] = field(default_factory=list)
    lanes: dict[str, Any] = field(default_factory=dict)
    launches: dict[str, dict[str, Any]] = field(default_factory=dict)
    owners: dict[str, str] = field(default_factory=dict)
    epochs: dict[str, int] = field(default_factory=dict)
    launches_remaining: int | None = None
    next_in_s: int = 270
    paused: bool = False
    killed: bool = False
    send_max_chars: int = 4000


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
        keep = max(0, len(raw) - (len(fenced(candidate)) - maximum))
        candidate = raw[:keep]
        # Escaping can expand '<' and '&'. Shrink by the measured excess, never cut a tag.
        for _ in range(16):
            overflow = len(fenced(candidate)) - maximum
            if overflow <= 0 or not candidate:
                break
            candidate = candidate[:-overflow]
    result = fenced(candidate)
    bounded = len(result) <= maximum
    return {
        "text": result,
        "chars": len(result),
        "bounded": bounded,
        "truncated": truncated or not bounded,
        **({"source": {"id": ident, "by": by}} if not full else {}),
    }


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


def _approval_identity(value: Any) -> dict[str, str]:
    data = dict(value or {})
    identity = {key: str(data.get(key) or "") for key in ("id", "digest", "expires_at")}
    if not all(identity.values()):
        raise ValueError("approve-relay requires an approval with id, digest and expires_at")
    return identity


def mechanical_action(
    cfg: Any,
    verb: str,
    *,
    item: str = "",
    lane: str = "",
    controller: str = "",
    repo: Path | str | None = None,
    why: str = "",
    evidence: list[dict[str, Any]] | None = None,
    approval: dict[str, Any] | None = None,
    queue_kind: str = "approval",
) -> dict[str, Any]:
    """One protocol action with a real CLI and MCP route for the control session."""

    if verb not in VERBS:
        raise ValueError(f"unknown dispatch action {verb!r}")
    args: dict[str, Any] = {}
    approved: dict[str, str] | None = None
    if verb == "recover":
        # Unsafe/adopt cases keep the monitor's more specific --adopt call. This generic
        # fallback is only the same/missing-holder claim the monitor allows directly.
        cli = f"ddflow claim {shlex.quote(item)}"
        tool, args = "ddflow_claim", {"id": item}
    elif verb == "complete":
        reason = why or "merged work was not completed"
        cli = f"ddflow complete {shlex.quote(item)} --auto --reason {shlex.quote(reason)}"
        tool, args = "ddflow_complete", {"id": item, "auto": True, "reason": reason}
    elif verb == "verify":
        cli = f"ddflow verify {shlex.quote(item)}"
        tool, args = "ddflow_verify", {"id": item}
    elif verb == "approve-relay":
        approved = _approval_identity(approval)
        # These are the existing read-only harness/digest ask channels: the control session
        # puts their rendered payload to the operator. No approval is created or consumed.
        cli = f"ddflow approvals ask {shlex.quote(approved['id'])}"
        tool, args = "ddflow_digest", {"ask": f"{queue_kind}:{approved['id']}"}
    elif verb == "park":
        why = why or "dispatch parking requested"
        target = item or lane
        command = f"ddflow lanes park {shlex.quote(target)} --reason {shlex.quote(why)}"
        cli = command
        tool, args = "ddflow_lanes", {"view": "park", "lane": target, "item": item, "text": why}
    elif verb == "resume":
        cli = f"ddflow lanes resume {shlex.quote(lane)}"
        tool, args = "ddflow_lanes", {"view": "resume", "lane": lane}
    elif verb == "refill":
        cli = f"ddflow claim {shlex.quote(item)}"
        tool, args = "ddflow_claim", {"id": item}
    else:
        # wait and stop both re-read the state. Removing a stop file is deliberately a
        # person's act, not a hidden self-clearing command.
        cli = "ddflow dispatch --plan"
        tool, args = "ddflow_dispatch", {"plan": True}
    cli = _target(cli, args, controller, repo)
    mode = _mode(cfg, verb)
    detail = why or {
        "wait": "no admitted action; re-read after next_check_s",
        "stop": "dispatch is stopped; inspect the recorded stop reason",
        "approve-relay": "surface the exact pending ask; do not create or consume an approval",
    }.get(verb, verb)
    result = {
        "schema": ACTION_SCHEMA,
        "id": _action_id(verb, lane, item),
        "verb": verb,
        "mode": mode,
        "state": "actionable" if verb not in {"wait", "stop"} else verb,
        "lane": lane,
        "item": item,
        "owner": "operator" if mode == "ask" else (controller or "control-session"),
        "why": detail,
        "evidence": evidence or [{"kind": "orchestrator.monitor", "detail": detail}],
        "actor": dict(ACTOR),
        "next_call": _call(cli, tool, args),
    }
    if approved is not None:
        reason = (
            f"Pending approval {approved['id']} (digest {approved['digest']}, "
            f"expires {approved['expires_at']}): {detail}"
        )
        result.update(
            {
                "why": reason,
                "approval": approved,
                "evidence": [
                    {"kind": "orchestrator.monitor", "detail": detail},
                    {"kind": "approval", **approved},
                ],
                "question": reason,
            }
        )
    return result


def _mode(cfg: Any, verb: str) -> str:
    return cfg.dispatch.act.get(verb) or ("auto" if verb in AUTO else "ask")


def _legacy_mcp_payload(text: str) -> dict[str, Any] | None:
    """Translate a legacy ``tool JSON-object`` payload, without dropping its arguments."""
    tool, _, encoded = text.strip().partition(" ")
    if not tool:
        return None
    try:
        arguments = json.loads(encoded) if encoded.strip() else {}
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(arguments, dict):
        return None
    return {"tool": tool, "arguments": arguments}


def _monitor_call(
    cfg: Any, row: dict[str, Any], verb: str, item: str, lane: str, controller: str, repo: Any
) -> dict[str, Any]:
    if verb == "approve-relay":
        return mechanical_action(
            cfg,
            verb,
            item=item,
            lane=lane,
            controller=controller,
            repo=repo,
            approval=row.get("approval"),
            queue_kind=row.get("queue_kind", "approval"),
        )["next_call"]
    if verb == "refill":
        # A launch-template lane is advice, not a provider/model assumption. Its stable
        # identity receives the same generic claim and launch brief as a self lane.
        lane = lane or controller
        args = {"id": item, "as_agent": lane}
        cli = _target(f"ddflow claim {shlex.quote(item)}", args, lane, repo)
        return _call(cli, "ddflow_claim", args)
    call = row.get("next_call")
    if isinstance(call, dict) and call.get("cli") and call.get("mcp"):
        mcp = call["mcp"]
        if isinstance(mcp, str):
            normalized = _legacy_mcp_payload(mcp)
            if normalized is not None:
                return {**call, "mcp": normalized}
        if isinstance(mcp, dict):
            tool = mcp.get("tool") or mcp.get("m")
            arguments = mcp.get("arguments", mcp.get("a", {}))
            if isinstance(tool, str) and tool and isinstance(arguments, dict):
                details = {k: v for k, v in mcp.items() if k not in {"m", "a"}}
                return {
                    **call,
                    "mcp": {**details, "tool": tool, "arguments": dict(arguments)},
                }
    # Malformed or pre-@2 monitor calls degrade this row; they never abort the other rows.
    return mechanical_action(
        cfg,
        verb,
        item=item,
        lane=lane,
        controller=controller,
        repo=repo,
        approval=row.get("approval"),
    )["next_call"]


def _monitor_evidence(row: dict[str, Any], why: str) -> list[dict[str, Any]]:
    evidence = [{"kind": "orchestrator.monitor", "detail": why}]
    approval = row.get("approval") or {}
    if approval:
        evidence.append({"kind": "approval", **_approval_identity(approval)})
    return evidence


def _launch_budget_row(action: dict[str, Any], remaining: int | None) -> dict[str, Any]:
    if action["verb"] != "refill" or action.get("state") != "actionable" or remaining != 0:
        return action
    detail = "dispatch.launches_per_h allowance is exhausted; no automatic refill may launch"
    bounded = {
        **action,
        "mode": "ask",
        "state": "waiting_operator",
        "owner": "operator",
        "blocker": {"kind": "launch_budget", "detail": detail},
        "question": f"{detail}. To start it explicitly: {action['next_call']['cli']}",
    }
    bounded.pop("agent_action", None)
    return bounded


def _blocked_launch(
    action: dict[str, Any], blocked: dict[str, Any], controller: str, repo: Any
) -> dict[str, Any]:
    requested = str(blocked.get("requested_lane") or "")
    owner = str(blocked.get("owner") or "")
    epoch = int(blocked.get("epoch") or 0)
    adopt = owner.startswith("adoptable:") or owner in {"unowned", "orphan"}
    if adopt:
        why = f"launch lane {requested} is orphaned/unowned; explicit adoption is required"
        command = f"ddflow lanes adopt {shlex.quote(requested)}"
        args: dict[str, Any] = {"view": "adopt", "lane": requested}
        if epoch > 0:
            command += f" --epoch {epoch}"
            args["epoch"] = epoch
    else:
        why = f"launch lane {requested} is controlled by another live session; choose an owned lane"
        command = "ddflow lanes owners"
        args = {"view": "owners"}
    cli = _target(command, args, controller, repo)
    why += "; automatic refill withheld"
    return {
        **action,
        "mode": "ask",
        "state": "waiting_operator",
        "owner": "operator",
        "lane": "",
        "requested_lane": requested,
        "why": why,
        "attempt_budget": 0,
        "blocker": {"kind": "launch_ownership", "detail": why, **blocked},
        "evidence": [
            *action.get("evidence", []),
            {"kind": "launch_ownership", **blocked},
        ],
        "question": f"{why}. {('Adopt explicitly, then re-read dispatch' if adopt else 'Choose an owned lane')}: {cli}",
        "next_call": _call(cli, "ddflow_lanes", args),
    }


def _off_action(row: dict[str, Any], verb: str, lane: str, item: str) -> dict[str, Any]:
    result = dict(row)
    result.pop("agent_action", None)
    source_verb = str(row.get("verb") or "")
    why = str(row.get("why") or (row.get("blocker") or {}).get("detail") or source_verb)
    result.update(
        {
            "schema": ACTION_SCHEMA,
            "id": str(row.get("id") or _action_id(verb, lane, item))
            .replace("fill:", "refill:", 1)
            .replace("question:", "approve-relay:", 1),
            "verb": verb,
            "mode": "off",
            "lane": lane,
            "item": item,
            "why": why,
            "actor": dict(ACTOR),
        }
    )
    return result


def _attach_approval(result: dict[str, Any], row: dict[str, Any], why: str) -> dict[str, Any]:
    approved = _approval_identity(row.get("approval"))
    result["approval"] = approved
    result["question"] = (
        f"{result.get('question') or why} Relay approval {approved['id']} "
        f"with exact digest {approved['digest']} before it expires at {approved['expires_at']}."
    )
    return result


def _monitor_action(
    cfg: Any,
    row: dict[str, Any],
    *,
    controller: str,
    repo: Path | str | None,
    launch: dict[str, Any],
    send_max_chars: int,
) -> dict[str, Any]:
    source_verb = str(row.get("verb") or "")
    verb = _contract_verb(source_verb)
    item = str(row.get("item") or "")
    lane = str(launch.get("lane") or row.get("lane") or "")
    if row.get("mode") == "off" or _mode(cfg, verb) == "off":
        return _off_action(row, verb, lane, item)
    if verb == "refill":
        lane = lane or controller
    call = _monitor_call(cfg, row, verb, item, lane, controller, repo)
    why = str(row.get("why") or (row.get("blocker") or {}).get("detail") or source_verb)
    result = {
        **row,
        "schema": ACTION_SCHEMA,
        "id": str(row.get("id") or _action_id(verb, lane, item))
        .replace("fill:", "refill:", 1)
        .replace("question:", "approve-relay:", 1),
        "verb": verb,
        "mode": _mode(cfg, verb),
        "lane": lane,
        "item": item,
        "why": why,
        "evidence": _monitor_evidence(row, why),
        "actor": dict(ACTOR),
        "next_call": call,
    }
    if launch.get("blocked") and result["mode"] != "off":
        result = _blocked_launch(result, launch["blocked"], controller, repo)
        result.pop("agent_action", None)
    if result["mode"] == "ask":
        result.pop("agent_action", None)
        if result.get("state") == "actionable":
            result["owner"] = "operator"
    result = _attach_approval(result, row, why) if verb == "approve-relay" else result
    if launch.get("brief"):
        result["send"] = bounded_send(launch["brief"], max_chars=send_max_chars)
    if launch.get("harness") is not None:
        result["harness"] = harness_capabilities(launch["harness"])
    return result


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


def _peer(lane: str, facts: dict[str, Any], controller: str) -> dict[str, Any]:
    return {
        "lane": lane,
        "item": str(facts.get("item") or ""),
        "controller": controller,
        "read_only": True,
        "why": "controlled by another session; never steered",
    }


def _stable(value: Any) -> Any:
    """Strip per-call deadline/render noise before fingerprinting a semantic stream."""

    if isinstance(value, dict):
        return {
            k: _stable(v)
            for k, v in sorted(value.items())
            if k not in {"deadline_at", "question", "tick_id", "unchanged"}
        }
    if isinstance(value, (list, tuple)):
        return [_stable(v) for v in value]
    return value


def fingerprint(
    actions: list[dict[str, Any]], peers: list[dict[str, Any]], state: str, caps: dict[str, int]
) -> str:
    return DG.of_obj(
        _stable({"actions": actions, "peers": peers, "state": state, "caps": caps}), length=24
    )


def _contract_verb(source: str) -> str:
    return {"fill": "refill", "question": "approve-relay"}.get(source, source)


def _disabled(cfg: Any, source: str) -> bool:
    """Permission-off is resolved before admission/capacity use, not after it."""
    return _mode(cfg, _contract_verb(source)) == "off"


def _monitored(
    cfg: Any, rows: list[dict[str, Any]], rest: Rest, controller: str, repo: Any
) -> tuple[list[dict[str, Any]], int]:
    actions: list[dict[str, Any]] = []
    omitted = 0
    for row in rows:
        source_verb = str(row.get("verb") or "")
        verb = _contract_verb(source_verb)
        if rest.paused and verb in {"recover", "resume", "refill"}:
            omitted += 1
            continue
        action = _monitor_action(
            cfg,
            row,
            controller=controller,
            repo=repo,
            launch=rest.launches.get(str(row.get("item") or ""), {}),
            send_max_chars=rest.send_max_chars,
        )
        if action["mode"] == "off":
            omitted += 1
        else:
            actions.append(_launch_budget_row(action, rest.launches_remaining))
    return actions, omitted


def _merge_resume(actions: list[dict[str, Any]], lane: str, item: str, why: str) -> bool:
    existing = next(
        (
            a
            for a in actions
            if a["verb"] in {"recover", "resume", "refill"}
            and item
            and a["item"] == item
            and (not a.get("lane") or a["lane"] == lane)
        ),
        None,
    )
    if existing is None:
        return False
    # One lane/item is one act. The advisor adds why the lane stopped, but must not race
    # the monitor's recovery/continuation call against the same worktree.
    existing["evidence"].append({"kind": "lanes.advise", "detail": why})
    if not existing.get("lane"):
        existing["lane"] = lane
    return True


def _adoptable(owner: str) -> bool:
    return not owner or owner in {"unowned", "orphan"} or owner.startswith("adoptable:")


def _adopt_resume(
    cfg: Any, lane: str, item: str, controller: str, repo: Any, why: str, epoch: int = 0
) -> dict[str, Any]:
    action = mechanical_action(
        cfg, "resume", lane=lane, item=item, controller=controller, repo=repo, why=why
    )
    args: dict[str, Any] = {"view": "adopt", "lane": lane}
    command = f"ddflow lanes adopt {shlex.quote(lane)}"
    if epoch > 0:
        command += f" --epoch {epoch}"
        args["epoch"] = epoch
    cli = _target(command, args, controller, repo)
    action.update(
        {
            "mode": "off" if _mode(cfg, "resume") == "off" else "ask",
            "state": "waiting_operator",
            "owner": "operator",
            "why": f"{why}; unowned/orphan lane requires explicit adoption, never automatic steering",
            "next_call": _call(cli, "ddflow_lanes", args),
            "question": f"Adopt {lane} explicitly, then let the control session resume it: {cli}",
        }
    )
    return action


def _self_control(controller: str, owner: str, lane: str) -> bool:
    """A matching name without an owner record is self only with genuinely no owner."""
    return controller == owner or (not owner and lane == controller)


def _needs_adoption(controller: str, lane: str, owner: str) -> bool:
    return _adoptable(owner) and bool(owner or lane != controller)


def _steered_step(
    cfg: Any,
    rest: Rest,
    controller: str,
    repo: Any,
    actions: list[dict[str, Any]],
    move: Any,
    lane: str,
    facts: dict[str, Any],
    owner: str,
) -> tuple[dict[str, Any] | None, int]:
    kind = str(getattr(move, "verb", "") or "").upper()
    why = str(getattr(move, "text", "") or kind.lower())
    item = str(facts.get("item") or "")
    verb = {"RESUME": "resume", "YIELD": "park", "NUDGE": "wait"}.get(kind, "wait")
    adopt = verb == "resume" and _needs_adoption(controller, lane, owner)
    if rest.paused and verb == "resume":
        return None, 1
    if verb == "resume" and _merge_resume(actions, lane, item, why):
        return None, 0
    if adopt:
        action = _adopt_resume(
            cfg,
            lane,
            item,
            controller,
            repo,
            why,
            epoch=rest.epochs.get(lane, int(facts.get("owner_epoch") or 0)),
        )
    else:
        action = mechanical_action(
            cfg,
            verb,
            item=item,
            lane=lane,
            controller=controller,
            repo=repo,
            why=why,
            evidence=[{"kind": "lanes.advise", "detail": why}],
        )
    return (None, 1) if action["mode"] == "off" else (action, 0)


def _steered(
    cfg: Any, rest: Rest, controller: str, repo: Any, actions: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    peers: list[dict[str, Any]] = []
    omitted = 0
    for move in rest.moves:
        lane = str(getattr(move, "lane", "") or "")
        facts = _lane_facts(rest.lanes, lane)
        owner = rest.owners.get(lane) or str(facts.get("owner") or facts.get("controller") or "")
        kind = str(getattr(move, "verb", "") or "").upper()
        adopt = kind == "RESUME" and _needs_adoption(controller, lane, owner)
        if not _self_control(controller, owner, lane) and not adopt:
            peers.append(_peer(lane, facts, owner))
            continue
        action, skipped = _steered_step(
            cfg, rest, controller, repo, actions, move, lane, facts, owner
        )
        omitted += skipped
        if action is not None:
            actions.append(action)
    return actions, peers, omitted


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
            f"{selected['next_call']['cli']}. dispatch.actions_max is zero."
        ),
    }
    # Preserve the exact question and tool-call, but never copy executable delegation.
    result.pop("agent_action", None)
    return result


def _wait_budget(relays: list[Any], explicit: list[Any], passive_budget: int) -> int:
    return 0 if relays or explicit else passive_budget


def _passive_zero_fallback(work: list[dict[str, Any]], explicit: list[dict[str, Any]]):
    """Keep one passive zero-budget route without duplicating the person-specific asks."""
    explicit_ids = {id(action) for action in explicit}
    remaining_work = [action for action in work if id(action) not in explicit_ids]
    selected = next(
        (a for a in remaining_work if a["verb"] in {"recover", "resume"}),
        remaining_work[0] if remaining_work else None,
    )
    return _zero_cap(selected) if selected is not None else None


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


def _passive_groups(manual: list[dict[str, Any]], explicit: list[dict[str, Any]]):
    unsafe = next(
        (
            a
            for a in manual
            if a["verb"] in {"recover", "resume"} and a.get("state") == "operator_unavailable"
        ),
        None,
    )
    deferred = [a for a in manual if a not in explicit and a is not unsafe]
    return unsafe, deferred


def _positive_rows(relays, selected, unsafe, deferred, explicit, waits, budget):
    visible = deferred[:budget]
    wait_budget = _wait_budget(relays, explicit, budget - len(visible))
    return (
        relays + selected + ([unsafe] if unsafe else []) + visible + explicit + waits[:wait_budget]
    )


def _bounded(
    cfg: Any,
    actions: list[dict[str, Any]],
    controller: str,
    repo: Any,
    launches_remaining: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    # Person questions never hide behind the autonomous cap. Other rows share the cap;
    # with none left one visible wait replaces an empty/silent result.
    relays = [a for a in actions if a["verb"] == "approve-relay"]
    waits = [a for a in actions if a["verb"] == "wait"]
    work = [a for a in actions if a["verb"] not in {"approve-relay", "wait"}]
    available = [a for a in work if a.get("state") == "actionable"]
    manual = [
        a
        for a in work
        if a.get("state") == "waiting_operator"
        or (a["verb"] in {"recover", "resume"} and a.get("state") != "actionable")
    ]
    cap = max(0, int(cfg.dispatch.actions_max))
    selected = _auto_select(cfg, available, cap, launches_remaining)
    explicit = [a for a in manual if a.get("state") == "waiting_operator"]
    passive_budget = max(0, cap - len(selected))
    # One unsafe manual recovery preserves the old independent-work guarantee. Other
    # deferred rows still share the remaining cap with waits, never exceed it silently.
    unsafe, deferred = _passive_groups(manual, explicit)
    if cap:
        kept = _positive_rows(relays, selected, unsafe, deferred, explicit, waits, passive_budget)
    else:
        # Preserve the dispatch@1 single visible fallback for passive unavailable work.
        fallback = _passive_zero_fallback(work, explicit)
        kept = [
            *relays,
            *explicit,
            *([fallback] if fallback is not None else []),
            *waits[: _wait_budget(relays, explicit, passive_budget)],
        ]
    omitted = len(actions) - len(kept)
    if not kept and cap and _mode(cfg, "wait") != "off":
        kept = [
            mechanical_action(
                cfg,
                "wait",
                controller=controller,
                repo=repo,
                evidence=[{"kind": "queue.next", "detail": "no ready or monitored work"}],
            )
        ]
    return kept, omitted


def _caps(cfg: Any, rest: Rest) -> dict[str, int]:
    remaining = rest.launches_remaining
    return {
        "actions_max": max(0, int(cfg.dispatch.actions_max)),
        "resume_per_lane_h": max(0, int(cfg.dispatch.resume_per_lane_h)),
        "launches_per_h": max(0, int(cfg.dispatch.launches_per_h)),
        "launches_remaining": cfg.dispatch.launches_per_h if remaining is None else remaining,
    }


def _result(
    cfg: Any,
    actions: list[dict[str, Any]],
    peers: list[dict[str, Any]],
    omitted: int,
    *,
    rest: Rest,
    state: str = "",
) -> dict[str, Any]:
    if not state:
        actionable = any(
            a.get("state") in {"actionable", "waiting_operator"} and a["verb"] != "wait"
            for a in actions
        )
        if rest.paused:
            state = "paused"
        elif not actions:
            state = "waiting"
        elif actionable:
            state = "work"
        else:
            state = "blocked" if actions[0]["verb"] != "wait" else "waiting"
    body = {
        "schema": SCHEMA,
        "state": state,
        "actions": actions,
        "actions_total": len(actions) + omitted,
        "actions_omitted": omitted,
        "peers": sorted(peers, key=lambda p: p["lane"]),
        "actor": dict(ACTOR),
        "caps": _caps(cfg, rest),
        "next_in_s": max(0, int(rest.next_in_s)),
        "next_check_s": max(0, int(rest.next_in_s)),
    }
    fp = fingerprint(actions, body["peers"], state, body["caps"])
    return {**body, "fingerprint": fp, "tick_id": f"tick:{fp}", "unchanged": False}


def contract(
    cfg: Any,
    rows: list[dict[str, Any]],
    *,
    rest: Rest | None = None,
    controller: str = "",
    repo: Path | str | None = None,
) -> dict[str, Any]:
    """Compose monitor, steer/park and next-fallback rows under the protocol bounds."""
    rest = rest or Rest()
    if rest.killed:
        stop = mechanical_action(
            cfg,
            "stop",
            controller=controller,
            repo=repo,
            why=str(stop_path(repo or ".")),
            evidence=[{"kind": "kill_file", "path": str(stop_path(repo or "."))}],
        )
        if stop["mode"] == "off":
            return _result(cfg, [], [], 1, rest=rest, state="killed")
        return _result(cfg, [stop], [], 0, rest=rest, state="killed")
    actions, omitted = _monitored(cfg, rows, rest, controller, repo)
    actions, peers, skipped = _steered(cfg, rest, controller, repo, actions)
    actions, capped = _bounded(cfg, actions, controller, repo, rest.launches_remaining)
    return _result(cfg, actions, peers, omitted + skipped + capped, rest=rest)


def is_paused(events: Any) -> bool:
    """The newest global ``dispatch.paused`` flag, default false on old logs."""

    for event in reversed(list(events)):
        if event.kind == "dispatch.paused":
            return bool(event.data.get("paused"))
    return False


def acted_fingerprints(events: Any) -> set[str]:
    return {
        str(event.data.get("fingerprint") or "")
        for event in events
        if event.kind == "dispatch.acted" and event.data.get("fingerprint")
    }
