"""Launch, ownership, verification and action-stream projection for dispatch."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import clock as KLOCK
from ..core import outcome as O
from ..infra.log._read_verified import _unterminated_shards
from ..services import dispatch as PLAN
from ..services import harnessreg as HR
from ..services import orchestrator as ORCH
from ..services import verify as VERIFY
from ..services.dispatch import actions as ACT
from ..services.dispatch.actions_common import _command_text
from ..services.lanes import owner as OW
from .briefing import agent_brief as _agent_brief
from .dispatch_admission import _admitted_start_items
from .dispatch_pause import _complete_pause_evidence


def _fact_harness(facts: Any) -> Any:
    identifier = (
        facts.get("harness") if isinstance(facts, dict) else getattr(facts, "harness", None)
    )
    return HR.get(identifier) if identifier else None


def _row_harness(read: Any, row: dict[str, Any], lane_facts: dict[str, Any]) -> Any:
    if row["lane"] in read.templates:
        return HR.get(read.templates[row["lane"]].harness)
    return _fact_harness(lane_facts.get(row["lane"]))


def _launch_allowed(
    lane: str, owners: dict[str, str], controller: str, *, fresh_control_session: bool = False
) -> bool:
    """Only actual owners constrain a fresh claim; ownerless labels are not live peers."""
    owner = owners.get(lane, "")
    if owner in {"", controller}:
        return True
    return fresh_control_session and owner in {"unowned", "adoptable:unowned"}


def _launches(
    read: Any,
    lane_facts: dict[str, Any],
    owners: dict[str, str] | None = None,
    epochs: dict[str, int] | None = None,
    brief_text=None,
) -> dict[str, dict[str, Any]]:
    withheld = ORCH.withheld_action_items(
        read.cfg, read.monitored, read.remaining, read.recovery_blocks
    )
    admitted = _admitted_start_items(read.monitored_rows)
    owners = owners or {}
    epochs = epochs or {}
    read.rows = [
        row
        for row in read.rows
        if row["item"] not in withheld
        and row["item"] in admitted
        and _launch_allowed(row["lane"], owners, read.me, fresh_control_session=True)
    ]
    launches = {
        row["item"]: {
            "lane": row["lane"],
            "brief": row["brief"],
            "harness": _row_harness(read, row, lane_facts),
        }
        for row in read.rows
    }
    # No launch template is required: `next`'s own ready fallback is a first-class refill.
    for action in read.monitored_rows:
        if (
            action["verb"] == "fill"
            and action["item"] in admitted
            and action["item"] not in withheld
            and action["state"] == "actionable"
        ):
            lane = str(action.get("lane") or read.me or "control-session")
            if not _launch_allowed(lane, owners, read.me, fresh_control_session=True):
                launches.setdefault(
                    action["item"],
                    {
                        "blocked": {
                            "requested_lane": lane,
                            "owner": owners.get(lane, ""),
                            "epoch": int(epochs.get(lane, 0)),
                        }
                    },
                )
                continue
            facts = lane_facts.get(lane)
            launches.setdefault(
                action["item"],
                {
                    "lane": lane,
                    "brief": brief_text(read.repo, action["item"], lane, read.me)
                    if read.briefs and brief_text is not None
                    else "",
                    "harness": _fact_harness(facts),
                },
            )
    return launches


def _eligible_verify_candidate(read: Any, ev: Any) -> Any | None:
    """Return a completed item in scope and window, without counting a probe."""
    if ev.kind != "item.completed":
        return None
    if read.scope_ids is not None and ev.subject not in read.scope_ids:
        return None
    item = read.st.items.get(ev.subject)
    if item is None or item.removed or item.state != "done" or not item.is_work:
        return None
    first_time = read.now - read.cfg.dispatch.verify_window_s
    if first_time <= KLOCK.epoch(ev.ts, default=read.now) <= read.now:
        return item
    return None


def _verification_rows(read: Any) -> list[dict[str, Any]]:
    window = read.cfg.dispatch.verify_window_s
    limit = getattr(read.cfg.dispatch, "verify_scan_limit", 32)
    if window <= 0 or read.cfg.dispatch.actions_max <= 0 or limit <= 0:
        return []
    if ACT._disabled(read.cfg, "verify"):
        return []
    rows: list[dict[str, Any]] = []
    checked: set[str] = set()
    attempts = 0
    for ev in reversed(read.events):
        if attempts >= limit:
            break
        item = _eligible_verify_candidate(read, ev)
        if item is None or ev.subject in checked:
            continue
        checked.add(ev.subject)
        attempts += 1
        report = VERIFY.check(read.repo, read.cfg, read.st, read.events, item.id)
        if not report.completed:
            continue
        row = ORCH.action_row(
            read.cfg,
            ORCH.Act("verify", item.id, f"completed in verify window: {report.verdict}"),
            owner=read.me,
            now=read.now,
            repo=str(read.repo),
        )
        row["verification"] = report.as_data()
        rows.append(row)
        if len(rows) >= read.cfg.dispatch.actions_max:
            break
    return rows


def _owners(read: Any) -> tuple[dict[str, str], dict[str, str], dict[str, int]]:
    view = OW.view(
        read.events,
        read.st,
        read.cfg,
        read.now,
        OW.current_instance(read.cfg),
        show_all=True,
    )
    owners: dict[str, str] = {}
    items: dict[str, str] = {}
    epochs: dict[str, int] = {}
    for row in view["rows"]:
        lane = row["lane"]
        cls = row["class"]
        owners[lane] = (
            read.me
            if cls == "mine"
            else (f"adoptable:{cls}" if cls in {"unowned", "orphan"} else (row["session"] or cls))
        )
        items[lane] = sorted(row.get("items") or [""])[0]
        epochs[lane] = int(row.get("epoch") or 0)
    return owners, items, epochs


def _frame_evidence_complete(log: Any) -> bool:
    """Reject unreadable or unterminated shards without replaying history."""
    if getattr(log, "skipped_lines", 0):
        return False
    try:
        return not _unterminated_shards(log, log.shards())
    except AttributeError:
        # Injected in-memory histories have no file tail to verify.
        return True
    except (OSError, ValueError, TypeError):
        return False


def _valid_cursor(read: Any, since: str, fingerprint: str) -> bool:
    if not since:
        return False
    events = getattr(read, "events", None)
    if events is None:
        events = read.log.read_all()
    return bool(
        not read.monitor_dirty
        and since == fingerprint
        and _complete_pause_evidence(read.log, events)
        and _frame_evidence_complete(read.log)
    )


def _requires_audit(read: Any, stream: dict[str, Any]) -> bool:
    """Allow tick auditing, or any unknown pause state that must not release work."""
    events = getattr(read, "events", None)
    if events is None:
        events = read.log.read_all()
    if (
        not ACT.is_paused(events)
        and not stream["unchanged"]
        and not read.monitor_dirty
        and not _frame_evidence_complete(read.log)
    ):
        return True
    return (
        (read.mode == "tick" or not _complete_pause_evidence(read.log, events))
        and not stream["unchanged"]
        and not read.monitor_dirty
    )


def _brief_text(repo: Path, item: str, for_agent: str, agent: str) -> str:
    """Produce the same projection brief as before for starts and refill actors."""
    brief = _agent_brief(repo, item=item, for_agent=for_agent, agent=agent)
    return brief.data.get("brief") or "" if not brief.exit else ""


def _stream(read: Any, *, brief_text=None) -> dict[str, Any]:
    owners, peer_items, epochs = _owners(read)
    scoped_moves = list(read.moves)
    moved = {move.lane for move in read.moves}
    # A controller sees every named peer but never counts or steers one as idle capacity.
    scoped_moves.extend(
        PLAN.Move("PEER", lane, "peer lane (read only)")
        for lane, owner in sorted(owners.items())
        if owner not in {read.me, "", "unowned", "adoptable:unowned", "adoptable:orphan"}
        and lane not in moved
    )
    lane_facts = {lane.name: lane for lane in read.ledger}
    lane_facts.update(
        {
            lane: {"item": item}
            for lane, item in peer_items.items()
            if item and lane not in lane_facts
        }
    )
    read.advisory_lanes = {
        lane
        for lane in moved
        if ACT._adoptable(
            owner := owners.get(lane)
            or ACT._lane_facts(lane_facts, lane).get("owner")
            or ACT._lane_facts(lane_facts, lane).get("controller")
            or ""
        )
        and not ACT._self_control(read.me, owner, lane)
    }
    out = ACT.contract(
        read.cfg,
        [*read.monitored_rows, *_verification_rows(read)],
        rest=ACT.Rest(
            moves=scoped_moves,
            lanes=lane_facts,
            launches=_launches(read, lane_facts, owners, epochs, brief_text),
            owners=owners,
            epochs=epochs,
            launches_remaining=read.launch_remaining,
            resumes_remaining=read.remaining,
            next_in_s=read.cfg.dispatch.next_check_s,
            paused=ACT.is_paused(read.events) or not read.cfg.dispatch.enabled,
            send_max_chars=read.cfg.dispatch.send_max_chars,
        ),
        controller=read.me,
        repo=read.repo,
    )
    if any(action.get("deadline_at") is not None for action in out["actions"]):
        now = getattr(read, "now", None)
        if now is None:
            now = CLOCK.wall()
        epoch = int(now // max(1, read.cfg.lease.ttl_s))
        stable_caps = {**out["caps"]}
        stable_caps.pop("launches_remaining", None)
        out["fingerprint"] = ACT.fingerprint(
            out["actions"], out["peers"], out["state"], stable_caps, epoch=epoch
        )
        out["tick_id"] = f"tick:{out['fingerprint']}"
    return out


def _with_legacy_view(stream, *, mode: str = "plan", render) -> dict[str, Any]:
    """Build the caller's familiar legacy fields from this projection's action stream."""
    return {
        "mode": mode,
        "free": 0,
        "limit": 0,
        "starts": [],
        "moves": [],
        "chains": {"chains": []},
        **stream,
        "text": render([], [], [], stream.get("actions") or []),
    }


def _hard_stop(repo: Path, cfg, controller: str | None, mode: str, view) -> O.Outcome:
    """Return the initial guard's exact bounded hard-stop contract at any late transition."""
    stream = ACT.contract(
        cfg,
        [],
        rest=ACT.Rest(killed=True, next_in_s=cfg.dispatch.next_check_s),
        controller=controller,
        repo=repo,
    )
    return O.refused(
        "dispatch",
        f"dispatch is stopped by {ACT.stop_path(repo)}; inspect it before resuming",
        **view(stream, mode=mode),
    )


def _stop_if_requested(read, view) -> O.Outcome | None:
    """Recheck a stop without fabricating a success outcome when it is absent."""
    if not ACT.stop_path(read.repo).exists():
        return None
    return _hard_stop(
        read.repo,
        read.cfg,
        getattr(read, "me", None),
        getattr(read, "mode", "plan"),
        view,
    )


def _bounded_result_view(read, stream):
    """Build dispatch@2 and legacy presentation fields from one audited stream."""
    admitted = {
        action["item"]
        for action in stream["actions"]
        if action.get("mode") == "auto"
        and action.get("state") == "actionable"
        and action["verb"] in {"refill", "recover", "resume"}
    }
    read.rows = [row for row in read.rows if row["item"] in admitted]
    return {
        "mode": read.mode,
        "free": read.free,
        "limit": read.parallel.limit,
        "starts": read.rows,
        "moves": read.move_rows,
        "chains": read.lane_plan,
        **stream,
        "text": _render(read.rows, read.move_rows, read.lane_plan["chains"], stream["actions"]),
    }


def _allowed_resume_moves(move_rows, actions, action_modes=None, advisory_lanes=None):
    """Project admitted legacy steering, retaining adoptable-lane advisory-only hints."""
    # A legacy NUDGE follows an automatic wait. An exact ask/auto park row also supplies
    # admitted work; adoptable NUDGE/YIELD advice is handled separately in keep below.
    admitted = {
        (row.get("lane"), row.get("item"), row.get("verb"))
        for row in actions
        if row.get("verb") == "wait"
        or (row.get("verb") == "park" and row.get("mode") != "off")
        or (row.get("mode") == "auto" and row.get("state") == "actionable")
    }
    verbs = {
        "RESUME": {"refill", "recover", "resume"},
        "YIELD": {"park"},
        "NUDGE": {"wait"},
    }

    def keep(move):
        advisory = {"YIELD": "park", "NUDGE": "wait"}
        move_kind = str(move.get("verb") or "").upper()
        if move_kind in advisory:
            # Legacy steering is advisory, not an executable park/lease command.
            # Preserve it for adoptable lanes; actual foreign peers are removed earlier.
            # An explicitly off counterpart or configured mode withdraws that advisory.
            if (action_modes or {}).get(advisory[move_kind]) == "off":
                return False
            if any(
                row.get("verb") == advisory[move_kind] and row.get("mode") == "off"
                for row in actions
            ):
                return False
            if not actions:
                # Adoptable lanes retain advisory-only overload/stall hints; an owned
                # lane needs a corresponding admitted automatic wait instead.
                return move.get("lane") in (advisory_lanes or ())
            if any(
                row.get("verb") == "wait"
                and row.get("mode") == "auto"
                and not row.get("lane")
                and not row.get("item")
                for row in actions
            ):
                # The generic non-admitted-work fallback wait is advisory, not a
                # lane-closing automatic action that should erase adoptable hints.
                return True
            if move.get("lane") in (advisory_lanes or ()):
                # Adoptable-lane observations stay advisory without creating a
                # corresponding executable wait/park action. Matching/off checks ran first.
                return True
            if move_kind == "YIELD":
                return any(
                    row.get("verb") == "park"
                    and row.get("mode") != "off"
                    and row.get("lane") == move.get("lane")
                    for row in actions
                )
            wait_rows = [row for row in actions if row.get("verb") == "wait"]
            if any(
                row.get("mode") == "auto" and row.get("lane") == move.get("lane")
                for row in wait_rows
            ):
                return True
            # An explicit ask-mode person route may suppress passive waits without
            # removing the stall hint. Autonomous work filling the cap cannot reuse it.
            return any(row.get("mode") == "ask" for row in actions if row.get("verb") != "wait")
        required = verbs.get(str(move.get("verb") or "").upper(), {"wait"})
        return any(
            verb in required
            and (
                (lane and lane == move.get("lane"))
                or (not lane and item and item == move.get("item"))
            )
            for lane, item, verb in admitted
        )

    return [row for row in move_rows if keep(row)]


def _render(
    rows: list[dict],
    moves: list[dict],
    chain_rows: list[dict] | None = None,
    actions: list[dict] | None = None,
) -> str:
    """The human form: starts, bounded queue actions, steering, then the lane chains."""
    lines = [
        f"{i + 1}. {r['item']} -> {r['lane']}" + (f"  ({r['note']})" if r["note"] else "")
        for i, r in enumerate(rows)
    ]
    for a in actions or []:
        deadline = a.get("deadline_at", "-")
        budget = a.get("attempt_budget", 0)
        owner = a.get("owner", "control-session")
        command = _command_text(a["next_call"]["cli"])
        lines.append(
            f"{a['verb']} {a.get('lane') or a['item']} [owner {owner}; deadline {deadline}; "
            f"budget {budget}; mode {a.get('mode', 'ask')}]: {command}"
        )
    if moves:
        lines.append("steer " + "; ".join(f"{m['verb']} {m['lane']}" for m in moves))
    for c in chain_rows or []:
        if len(c["items"]) > 1 or c["after"]:
            wait = f"  (after {', '.join(c['after'])})" if c["after"] else ""
            lines.append(f"chain {c['id']}: {' > '.join(c['items'])}{wait}")
    return "\n".join(lines) if lines else "nothing to start now"
