"""The actor-neutral ``dispatch@2`` action stream (AD-tick-contract).

The control session performs the returned calls; ddflow does not assume a daemon, a
harness-native session-resume primitive, a provider or a model. This module is pure:
all queue, lane and harness facts arrive as arguments and equal facts produce equal ids
and fingerprints. Only the API's locked tick audit has a side effect.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from ...adapters import digest as DG
from ...core.dispatch_action import VERBS
from .actions_common import (
    ACTION_SCHEMA,
    ACTOR,
    Rest,
    _action_id,
    _adoptable,
    _call,
    _command_text,
    _has_approval_identity,
    _incomplete_approval,
    _lane_facts,
    _needs_adoption,
    _resume_policy,
    _self_control,
    _target,
    bounded_send,
    harness_capabilities,
    stop_path,
)

SCHEMA = "dispatch@2"
AUTO = frozenset({"recover", "complete", "resume", "verify", "refill", "wait"})
ASK = frozenset(VERBS) - AUTO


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
        "id": _contract_action_id(
            {"approval": approved or {}, "queue_kind": queue_kind}, verb, lane, item
        ),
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
    if verb == "refill" and row.get("state") == "actionable":
        # Only an admitted refill gets a claim; a launch-template lane's stable identity
        # receives the same generic claim and launch brief as a self lane.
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
    action = {**action}
    action.pop("agent_action", None)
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


def _contract_action_id(row: dict[str, Any], verb: str, lane: str, item: str) -> str:
    ident = str(row.get("id") or _action_id(verb, lane, item))
    if ident.startswith("fill:"):
        ident = "refill:" + ident.removeprefix("fill:")
    if ident.startswith("question:"):
        ident = "approve-relay:" + ident.removeprefix("question:")
    if verb == "approve-relay" and _has_approval_identity(row.get("approval")):
        approved = _approval_identity(row["approval"])
        queue_kind = str(row.get("queue_kind") or "approval")
        ident = f"{ident}:{queue_kind}:{approved['id']}:{approved['digest']}"
    return ident


def _off_action(row: dict[str, Any], verb: str, lane: str, item: str) -> dict[str, Any]:
    result = dict(row)
    result.pop("agent_action", None)
    source_verb = str(row.get("verb") or "")
    why = str(row.get("why") or (row.get("blocker") or {}).get("detail") or source_verb)
    result.update(
        {
            "schema": ACTION_SCHEMA,
            "id": _contract_action_id(row, verb, lane, item),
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


def _off_visibility(cfg, row, verb, item, lane, controller, repo) -> dict[str, Any]:
    result = _off_action(row, verb, lane, item)
    if verb == "approve-relay" and _has_approval_identity(row.get("approval")):
        result = _attach_approval(result, row, str(row.get("verb") or "approve-relay"))
        result["next_call"] = _monitor_call(cfg, row, verb, item, lane, controller, repo)
    elif verb == "approve-relay":
        result = _incomplete_approval(result["id"], item, lane, controller, repo, None)
        result.pop("agent_action", None)
        result["mode"] = "off"
    return result


def _unavailable_monitor_action(cfg, row, verb, item, lane, controller, repo):
    if row.get("mode") == "off" or _mode(cfg, verb) == "off":
        return _off_visibility(cfg, row, verb, item, lane, controller, repo)
    if verb == "approve-relay" and not _has_approval_identity(row.get("approval")):
        return _incomplete_approval(
            _contract_action_id(row, verb, lane, item),
            item,
            lane,
            controller,
            repo,
            row.get("deadline_at"),
        )
    return None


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
    if unavailable := _unavailable_monitor_action(cfg, row, verb, item, lane, controller, repo):
        return unavailable
    if verb == "refill":
        lane = lane or controller
    call = _monitor_call(cfg, row, verb, item, lane, controller, repo)
    why = str(row.get("why") or (row.get("blocker") or {}).get("detail") or source_verb)
    result = {
        **row,
        "schema": ACTION_SCHEMA,
        "id": _contract_action_id(row, verb, lane, item),
        "verb": verb,
        "mode": {"operator_unavailable": "ask"}.get(row.get("state"), _mode(cfg, verb)),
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
        if action["mode"] == "off" and verb not in {"approve-relay", "wait"}:
            omitted += 1
        else:
            actions.append(_launch_budget_row(action, rest.launches_remaining))
    return actions, omitted


def _merge_resume(
    actions: list[dict[str, Any]],
    lane: str,
    item: str,
    why: str,
    replacement: dict[str, Any] | None = None,
) -> bool:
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
    # The advisor adds why the lane stopped, but must not race an autonomous monitor
    # action with an adoption question for the same lane/item.
    if replacement is not None and replacement.get("mode") == "off":
        return False
    if replacement is not None:
        replacement["evidence"] = [
            *existing.get("evidence", []),
            {"kind": "lanes.advise", "detail": why},
            *replacement.get("evidence", []),
        ]
        actions[actions.index(existing)] = replacement
    else:
        existing["evidence"].append({"kind": "lanes.advise", "detail": why})
        if not existing.get("lane"):
            existing["lane"] = lane
    return True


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
            "id": f"{action['id']}:adopt:{epoch}",
            "mode": "off" if _mode(cfg, "resume") == "off" else "ask",
            "state": "waiting_operator",
            "owner": "operator",
            "why": f"{why}; unowned/orphan lane requires explicit adoption, never automatic steering",
            "next_call": _call(cli, "ddflow_lanes", args),
            "question": f"Adopt {lane} explicitly, then let the control session resume it: {cli}",
        }
    )
    return action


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
    if verb == "resume" and rest.paused:
        return None, 1
    adoption = (
        _adopt_resume(
            cfg,
            lane,
            item,
            controller,
            repo,
            why,
            epoch=rest.epochs.get(lane, int(facts.get("owner_epoch") or 0)),
        )
        if adopt
        else None
    )
    if verb == "resume" and _merge_resume(actions, lane, item, why, replacement=adoption):
        return None, 0
    if adopt:
        action = adoption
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
    if action["mode"] == "off":
        return None, 1
    if verb == "resume":
        return _resume_policy(cfg, rest, action), 0
    return action, 0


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
            # YIELD/NUDGE on an adoptable lane stay advisory only: no executable
            # park/wait action, but do not erase historical overload/stall advice.
            if kind not in {"YIELD", "NUDGE"} or not _adoptable(owner):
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
            f"{_command_text(selected['next_call']['cli'])}. dispatch.actions_max is zero."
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


def _manual_groups(cfg: Any, work: list[dict[str, Any]]):
    # The monitor may report zero-cap actions as unavailable. The configured
    # mode distinguishes an explicit person action from an automatic fallback.
    explicit = [
        a
        for a in work
        if a.get("state") == "waiting_operator"
        or (
            _mode(cfg, a["verb"]) == "ask"
            and a.get("state") in {"actionable", "operator_unavailable"}
        )
    ]
    manual = [
        a
        for a in work
        if a["verb"] in {"recover", "resume"}
        and a.get("state") != "actionable"
        and a not in explicit
    ]
    unsafe = next((a for a in manual if a.get("state") == "operator_unavailable"), None)
    return explicit, unsafe, [a for a in manual if a is not unsafe]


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
    # An exhausted launch allowance may already be operator-unavailable. Give that
    # exact work its person route before automatic selection, not a generic wait.
    work = [
        _launch_budget_row(a, launches_remaining)
        for a in actions
        if a["verb"] not in {"approve-relay", "wait"}
    ]
    available = [a for a in work if a.get("state") == "actionable" and a.get("mode") == "auto"]
    cap = max(0, int(cfg.dispatch.actions_max))
    selected = _auto_select(cfg, available, cap, launches_remaining)
    passive_budget = max(0, cap - len(selected))
    # One unsafe manual recovery preserves the old independent-work guarantee. Other
    # deferred rows still share the remaining cap with waits, never exceed it silently.
    explicit, unsafe, deferred = _manual_groups(cfg, work)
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
    if not kept and (cap or _mode(cfg, "wait") == "off"):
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
    # Monitor/compositor layers may re-evaluate an action verb after ownership is
    # decided. Never let that relabel a person-owned question as automatic work.
    actions = [
        {**action, "mode": "ask"}
        if action.get("mode") == "auto"
        and action.get("state") == "waiting_operator"
        and action.get("owner") == "operator"
        else action
        for action in actions
    ]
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
    stable_caps = {**body["caps"]}
    stable_caps.pop("launches_remaining", None)
    fp = fingerprint(actions, body["peers"], state, stable_caps)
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
    rest = rest or Rest(next_in_s=cfg.dispatch.next_check_s)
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
    actions, capped = _bounded(
        cfg, actions, controller, repo, _caps(cfg, rest)["launches_remaining"]
    )
    return _result(cfg, actions, peers, omitted + skipped + capped, rest=rest)


def valid_pause_evidence(events: Any) -> bool:
    """Whether every durable pause flag has an exact boolean value (including no flags)."""
    return all(
        event.kind != "dispatch.paused" or type(event.data.get("paused")) is bool
        for event in events
    )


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
        if event.kind == "dispatch.acted"
        and event.data.get("fingerprint")
        and (not event.id or event.id == event.compute_id())
    }
