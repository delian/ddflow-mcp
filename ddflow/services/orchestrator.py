"""The orchestrator's native wave loop: what a free lane claims next, and what to do
next at all (`fill_order`, then `monitor`).

The orchestration wave loop answers one steering question each wave: *what do I claim
next?* `ddflow next` already says which items may start; what was left to prose (the
orchestrator's prompt told the loop to recover-and-force, then bugs, then the rest) is
now code. `fill_order` is that policy as a pure, testable function, so the fill order a
coordination loop follows is one derivation, not a comment that drifts:

  1. ``recover``  -- an interrupted/orphaned item (RUNNING with no live lease):
     consume `action_row`'s bounded `next_call`, claiming missing/same-holder work and
     using `recover --adopt` for a foreign lease, so a crash's preserved work is
     recovered before anything new starts from scratch;
  2. ``bug``      -- an open-bug fix (bugs-first);
  3. ``unphased`` -- a task under no phase;
  4. ``ready``    -- the remaining ready items, by priority then id.

The schedule applies the same order through its ordering keys
(``core.schedule.order_key``), so `ddflow next` already offers items in this order;
`fill_order` reuses those keys rather than re-deriving them (one policy, two views) and
accepts the candidates the caller already has.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from typing import Any

from ..adapters.clock import DEFAULT as _CLOCK
from ..config import Config
from ..core.clock import epoch as _epoch
from ..core.events import Event
from ..core.graph import find_cycles
from ..core.model import Item, State
from ..core.schedule import Blocked, PlanCtx, bug_items, interrupted, order_key, plan
from .ask import engine as ASK
from .digest import collect_asks as ASK_KIND

#: The fill tiers, highest-value first (their proxies: recover, bug, unphased, ready).
FILL_ORDER: tuple[str, ...] = ("recover", "bug", "unphased", "ready")


def _ctx(
    cfg: Config,
    state: State,
    *,
    agent: str,
    now: float | None,
    live: dict,
    bugs: frozenset[str] | None,
    in_cycle: set[str] | None,
    cycles,
):
    """A schedule ``PlanCtx`` for ``fill_order``, derived only when the caller held none.

    The ORDER it ranks by is `core.schedule.plan`'s own keys, so this module agrees with
    `ddflow next`; ``now`` reads the clock port (`ddflow.adapters.clock`), the schedule
    layer's own source of "now". A caller that already folded a plan passes the pieces it
    read rather than deriving them a second time."""
    now = _CLOCK.wall() if now is None else now
    live = state.active_leases(now, cfg.lease.grace_s) if live is None else live
    cycles = list(find_cycles(state.live_by_id())) if cycles is None else cycles
    in_cycle = {n for c in cycles for n in c} if in_cycle is None else in_cycle
    if bugs is None:
        bugs = frozenset(bug_items(state, cfg)) if cfg.schedule.bugs_first else frozenset()
    return PlanCtx(state, cfg, agent, now, live, in_cycle, cycles, bugs)


def fill_order(
    cfg: Config,
    state: State,
    items,
    *,
    agent: str = "",
    now: float | None = None,
    live: dict | None = None,
    bugs: frozenset[str] | None = None,
    in_cycle: set[str] | None = None,
    cycles=None,
) -> list[Item]:
    """``items`` in fill order (recover, bug, unphased, ready). Stable: equal-ranked items
    keep their input order, so the caller's own tiebreak inside a tier is preserved."""
    ctx = _ctx(
        cfg,
        state,
        agent=agent or cfg.agent.id,
        now=now,
        live=live,
        bugs=bugs,
        in_cycle=in_cycle,
        cycles=cycles,
    )
    return sorted(items, key=order_key(ctx))


@dataclass(frozen=True)
class Act:
    """One action the native coordinator should take next, in value order.

    ``verb`` is ``recover`` (salvage an INTERRUPTED item), ``complete`` (record an
    item that merged but was never completed), ``resume`` (continue a clean paused
    checkpoint), ``fill`` (claim ready work) or ``question`` (surface an exact pending
    operator approval). ``item`` is the item id and ``why`` says what the action is for,
    worded so a caller can print it as-is."""

    verb: str
    item: str
    why: str = ""
    approval: dict[str, Any] | None = None
    holder: str = ""


def _pending_by_item(state: State, now: float) -> dict[str, list[dict[str, Any]]]:
    """Pending asks keyed to their item; expiry is deliberately not pending."""
    by_item: dict[str, list[dict[str, Any]]] = {}
    for row in ASK.pending(state, now):
        item = ""
        try:
            canon = json.loads(str(row.get("canon") or "{}"))
        except (TypeError, ValueError):
            canon = {}
        if isinstance(canon, dict):
            item = str(canon.get("item") or "")
        if not item and row.get("subject") in state.items:
            item = str(row["subject"])
        if item:
            by_item.setdefault(item, []).append(row)
    return by_item


def _cli_in_repo(cli: str, repo: str | None, *, owner: str = "") -> str:
    """Append the known target checkout and owner, shell-safely, to an untargeted builder call."""
    if owner:
        cli = f"{cli} --agent {shlex.quote(owner)}"
    if not repo:
        return cli
    return f"{cli} --repo {shlex.quote(repo)}"


def _question_row(cfg: Config, act: Act, now: float, repo: str | None = None) -> dict[str, Any]:
    approval = act.approval or {}
    expires_at = str(approval.get("expires_at") or "")
    deadline = int(_epoch(expires_at, default=now + cfg.lease.ttl_s))
    exact = {
        "id": str(approval.get("id") or ""),
        "digest": str(approval.get("digest") or ""),
        "expires_at": expires_at,
    }
    text = str(approval.get("text") or act.why)
    return {
        "schema": "dispatch_action@1",
        "id": f"question:{exact['id']}",
        "kind": "operator_question",
        "state": "waiting_operator",
        "verb": "question",
        "item": act.item,
        "owner": "operator",
        "blocker": {"kind": "operator_approval", "detail": act.why},
        "deadline_at": deadline,
        "attempt_budget": 0,
        "approval": exact,
        # The MCP payload channel addresses this same pending entry by its digest-queue kind.
        "queue_kind": (
            ASK_KIND.kind_of(approval)
            if approval.get("type") == "question" or "verb" in approval
            else "approval"
        ),
        "question": f"{text} Waiting until {expires_at} for that exact decision.",
        "next_call": {
            "cli": _cli_in_repo(f"ddflow approvals ask {shlex.quote(exact['id'])}", repo),
        },
        "agent_action": {
            "schema": "agent_action@1",
            "trust": "agent_reported",
            "kind": "operator_question",
            "question": text,
            "approval": exact,
            "waiting_deadline": deadline,
            "expect": (
                "surface this exact question through the local harness's chat question tool; "
                "continue independent actions and never consume the approval automatically"
            ),
        },
    }


def _holder_text(data: dict) -> str:
    return "" if data.get("holder") is None else str(data.get("holder"))


def _renew_activity(activity: dict[str, tuple[float, int, str]], ev, item: str) -> None:
    old = activity.get(item)
    at = ev.data.get("at")
    if old is None or at is None or _holder_text(ev.data) != old[2]:
        return  # metadata-only, former-holder, late and stale renewals never refresh this claim
    renewed_at = float(at)
    if renewed_at >= old[0]:
        activity[item] = (renewed_at, old[1], old[2])


def _recovery_eligible(item, when, awaiting, activity, cfg, now):
    previous = activity.get(item)
    lapsed = previous is not None and when - previous[0] > (previous[1] + cfg.lease.grace_s)
    if not now - cfg.recovery.window_s <= when <= now:
        return False
    return item in awaiting or lapsed


def remaining_resume_attempts(events, cfg: Config, now: float) -> dict[str, int]:
    """Remaining item resumes from the actual pause/expiry-to-acquire event history.

    ``dispatch`` stays read-only: it never claims an item or invents an attempt. A real
    re-claim or explicit ``lane.resumed`` after ``item.paused``, ``lane.parked``, a preceding
    lease's TTL lapsing or ``lease.expired`` is a durable attempt record inside
    ``recovery.window_s``; a bare release of still-running work also marks it awaitable,
    so repeated cycles exhaust predictably.
    """
    awaiting: set[str] = set()
    activity: dict[str, tuple[float, int, str]] = {}
    running: set[str] = set()
    used: dict[str, int] = {}
    for ev in events:
        item = ev.subject
        when = _epoch(ev.ts, default=now)
        if ev.kind == "item.started":
            running.add(item)
        if ev.kind in {"item.paused", "lane.parked", "lease.expired"}:
            awaiting.add(item)
        elif ev.kind == "lease.released" and item in running:
            awaiting.add(item)
        elif ev.kind == "lease.renewed":
            _renew_activity(activity, ev, item)
        elif ev.kind in {"lease.acquired", "lane.resumed"}:
            attempt_at = float(ev.data.get("at", when))
            if _recovery_eligible(item, attempt_at, awaiting, activity, cfg, now):
                used[item] = used.get(item, 0) + 1
            awaiting.discard(item)
            if ev.kind == "lane.resumed":
                # The claim that implements an explicit resume is the same attempt:
                # the stale lease it replaces must not be charged a second time.
                activity.pop(item, None)
            if ev.kind == "lease.acquired":
                activity[item] = (
                    attempt_at,
                    int(ev.data.get("ttl_s", cfg.lease.ttl_s)),
                    _holder_text(ev.data),
                )
        elif ev.kind in {"item.completed", "item.abandoned", "item.reworked"}:
            awaiting.discard(item)
            activity.pop(item, None)
    cap = max(0, cfg.dispatch.resume_per_lane_h)
    return {item: max(0, cap - count) for item, count in used.items()}


def _releases_current_claim(release: Event, acquisition: Event | None) -> bool:
    if acquisition is None or release.data.get("transfer"):
        return False
    holder = release.data.get("holder")
    claim = release.data.get("event")
    return (holder is None or holder == _holder_text(acquisition.data)) and (
        not claim or claim == (acquisition.id or acquisition.compute_id())
    )


def remaining_launches(events, cfg: Config, now: float) -> int:
    """Remaining fresh refill claims inside one hour of the durable event log.

    A first acquisition of each work generation and a refill after a deliberate
    release each use one launch; duplicate claims in one generation are exempt.
    Interrupted or parked work resumes through its separate budget.
    Unreadable timestamps and timestamps beyond the poll clock count at ``now``.
    """
    started: set[str] = set()
    acquired: dict[str, Event] = {}
    parked: set[str] = set()
    generations: dict[str, int] = {}
    charged: dict[str, int] = {}
    used = 0
    for ev in events:
        item = ev.subject
        if ev.kind in {"item.completed", "item.abandoned", "item.reopened", "item.reworked"}:
            generations[item] = generations.get(item, 0) + 1
            started.discard(item)
            acquired.pop(item, None)
            parked.discard(item)
        elif ev.kind in {"item.started", "lane.resumed"}:
            started.add(item)
            parked.discard(item)
        elif ev.kind in {"item.paused", "lane.parked"}:
            parked.add(item)
        elif ev.kind == "lease.released":
            if item not in parked and _releases_current_claim(ev, acquired.get(item)):
                generations[item] = generations.get(item, 0) + 1
                started.discard(item)
                acquired.pop(item, None)
        elif ev.kind == "lease.acquired":
            when = min(now, _epoch(ev.ts, default=now))
            generation = generations.get(item, 0)
            if item not in started and item not in parked and charged.get(item) != generation:
                # The generation's first acquisition owns its one launch, in or out of the window.
                charged[item] = generation
                used += now - 3600 <= when
            acquired[item] = ev
    return max(0, max(0, cfg.dispatch.launches_per_h) - used)


def withheld_action_items(
    cfg: Config,
    acts: list[Act],
    remaining: dict[str, int] | None = None,
    recovery_blocks: dict[str, str] | None = None,
) -> set[str]:
    """Items autonomous starts must withhold, decided before action rows are capped."""
    withheld: set[str] = set()
    for a in acts:
        if a.verb == "question":
            withheld.add(a.item)
            continue
        if a.verb not in {"recover", "resume", "fill"}:
            continue
        exhausted = cfg.dispatch.resume_per_lane_h <= 0 or (remaining or {}).get(a.item, 1) <= 0
        if (
            cfg.dispatch.actions_max <= 0
            or (a.verb in {"recover", "resume"} and exhausted)
            or (recovery_blocks or {}).get(a.item)
        ):
            withheld.add(a.item)
    return withheld


def _recover_call(act: Act, controller: str, recovery_block: str):
    """The one executable recovery route the measured safety verdict permits."""
    if recovery_block:
        return (
            f"ddflow claim {shlex.quote(act.item)} --approval request",
            "ddflow_claim",
            {"id": act.item, "approval": "request"},
        )
    if not act.holder or act.holder == controller:
        return f"ddflow claim {shlex.quote(act.item)}", "ddflow_claim", {"id": act.item}
    return (
        f"ddflow recover --item {shlex.quote(act.item)} --adopt --reason "
        f"{shlex.quote('bounded interrupted-item recovery')}",
        "ddflow_recover",
        {"item": act.item, "adopt": True, "reason": "bounded interrupted-item recovery"},
    )


def _action_available(
    cfg: Config, attempts: int, recovery_block: str, capacity_blocked: bool
) -> bool:
    return (
        not recovery_block
        and not capacity_blocked
        and cfg.dispatch.actions_max > 0
        and attempts > 0
    )


def _blocked_reason(recovery_block: str, capacity_blocked: bool) -> str:
    if recovery_block:
        return recovery_block
    if capacity_blocked:
        return (
            "No free schedule/worktree slot exists for autonomous work; the active holder "
            "owning its shared constraint must release it. Re-evaluate the exact dispatch "
            "instruction only after that release. No automatic retry is running."
        )
    return "The configured controller action/attempt budget is zero; no automatic retry is running."


def _blocker_kind(act: Act, recovery_block: str, capacity_blocked: bool) -> str:
    if capacity_blocked and not recovery_block:
        return "capacity"
    return "clean_pause" if act.verb == "resume" else "queue_action"


def _same_holder_block(cfg: Config, act: Act, controller: str) -> str:
    if (
        act.verb == "recover"
        and act.holder == controller
        and not cfg.lease.resume_own
        and cfg.lease.reclaim_policy == "report"
    ):
        return (
            "Same-holder plain resumption is disabled by resume_own=false/reclaim_policy=report; "
            "request approval for the required forced claim. No automatic retry is running."
        )
    return ""


def action_row(
    cfg: Config,
    act: Act,
    *,
    owner: str,
    now: float,
    remaining: int | None = None,
    repo: str | None = None,
    recovery_block: str = "",
    capacity_blocked: bool = False,
) -> dict[str, Any]:
    """Turn one monitor action into its bounded, transport-neutral controller instruction.

    The caller is the temporary owner: it must either make ``next_call`` itself or hand the
    same instruction to its local agent before ``deadline_at``. The existing lease TTL bounds
    that handoff and the dispatch knobs bound autonomous attempts; no daemon, model, harness
    or filesystem is assumed. In particular, a remote caller can forward ``agent_action`` to
    its local coding agent instead of receiving prose that nobody executes.
    """
    controller = owner or cfg.agent.id or "calling-controller"
    recovery_block = recovery_block or _same_holder_block(cfg, act, controller)
    if act.verb == "question":
        return _question_row(cfg, act, now, repo)
    attempts = (
        cfg.dispatch.resume_per_lane_h
        if act.verb in {"recover", "resume"}
        else cfg.dispatch.actions_max
    )
    if remaining is not None and act.verb in {"recover", "resume"}:
        attempts = min(attempts, max(0, remaining))
    available = _action_available(cfg, attempts, recovery_block, capacity_blocked)
    recover_call = _recover_call(act, controller, recovery_block)
    calls = {
        "recover": recover_call,
        "complete": (
            f"ddflow complete {shlex.quote(act.item)}",
            "ddflow_complete",
            {"id": act.item},
        ),
        "resume": (f"ddflow claim {shlex.quote(act.item)}", "ddflow_claim", {"id": act.item}),
        "verify": (f"ddflow verify {shlex.quote(act.item)}", "ddflow_verify", {"id": act.item}),
        "fill": (f"ddflow claim {shlex.quote(act.item)}", "ddflow_claim", {"id": act.item}),
    }
    cli, tool, arguments = calls[act.verb]
    if capacity_blocked and not recovery_block and act.verb in {"recover", "resume", "fill"}:
        cli, tool, arguments = (
            f"ddflow dispatch --item {shlex.quote(act.item)}",
            "ddflow_dispatch",
            {"item": act.item},
        )
    cli = _cli_in_repo(cli, repo, owner=controller)
    arguments["as_agent"] = controller
    row: dict[str, Any] = {
        "schema": "dispatch_action@1",
        "id": f"{act.verb}:{act.item}",
        "kind": {"recover": "recovery", "resume": "continuation"}.get(act.verb, "queue"),
        "state": "actionable" if available else "operator_unavailable",
        "verb": act.verb,
        "item": act.item,
        "owner": controller if available else "operator",
        "blocker": {
            "kind": _blocker_kind(act, recovery_block, capacity_blocked),
            "detail": recovery_block or act.why or "ready",
        },
        "deadline_at": int(now + cfg.lease.ttl_s),
        "attempt_budget": attempts if available else 0,
        "next_call": {"cli": cli, "mcp": {"tool": tool, "arguments": arguments}},
    }
    if act.verb in {"recover", "resume"} and available:
        row["agent_action"] = {
            "schema": "agent_action@1",
            "trust": "agent_reported",
            "call": row["next_call"]["mcp"],
            "prompt": {"name": "implement", "arguments": {"scope": act.item}},
            "expect": (
                "claim the preserved worktree, then run the ordinary implement gates; "
                "a refusal stays visible and no gate or approval is bypassed"
            ),
            "record": {
                "tool": "ddflow_gate",
                "arguments": {"action": "status", "id": act.item, "as_agent": controller},
            },
        }
    if not available:
        reason = _blocked_reason(recovery_block, capacity_blocked)
        row["question"] = (
            f"{act.verb.capitalize()} {act.item} manually before {row['deadline_at']}: "
            f"{row['next_call']['cli']}. {reason}"
        )
    return row


def continuation_row(
    cfg: Config,
    state: State,
    item: Item,
    *,
    note: str,
    owner: str,
    now: float,
    remaining: int | None = None,
    repo: str | None = None,
) -> dict[str, Any]:
    """The stop/pause handoff for one item, sharing the monitor's approval semantics."""
    approval = _pending_by_item(state, now).get(item.id, [None])[0]
    act = _queue_action(item, note=note)
    if approval is not None and act.verb != "complete":
        act = Act("question", item.id, "an exact operator decision is already pending", approval)
    return action_row(cfg, act, owner=owner, now=now, remaining=remaining, repo=repo)


def _paused_action(item: Item) -> Act:
    """A pause resumes through claim; its own gates revalidate the checkpoint."""
    return Act("resume", item.id, "clean paused checkpoint; claim to reverify and continue gates")


def _queue_action(item: Item, *, note: str = "") -> Act:
    if item.merged_sha:
        return Act("complete", item.id, f"merged ({item.merged_sha[:12]}) but not completed")
    if item.paused and not item.paused.get("uncommitted") and not item.paused.get("not_committed"):
        return _paused_action(item)
    if item.paused:
        return Act(
            "recover",
            item.id,
            note
            or f"checkpoint left {item.paused.get('uncommitted', 0)} file(s) uncommitted: "
            "inspect and salvage before resuming",
        )
    return Act("fill", item.id, note)


def _with_pending(state: State, acts: list[Act], now: float) -> list[Act]:
    pending = _pending_by_item(state, now)
    covered = {a.item for a in acts}
    result = []
    for item_id, approvals in pending.items():
        item = state.items.get(item_id)
        if item_id not in covered and item is not None and not item.terminal and not item.removed:
            for approval in approvals:
                result.append(
                    Act(
                        "question",
                        item_id,
                        "an exact operator decision is already pending",
                        approval,
                    )
                )
    for act in acts:
        if act.item in pending and act.verb != "complete":  # landed work never parks on stale asks
            for approval in pending[act.item]:
                result.append(
                    Act(
                        "question",
                        act.item,
                        "an exact operator decision is already pending",
                        approval,
                    )
                )
        else:
            result.append(act)
    return result


def _unclassified_ready(state, cfg, *, agent, now, hold, parallel, covered) -> list:
    return [
        it
        for it in plan(state, cfg, agent=agent, now=now, hold=hold, parallel=parallel).ready
        if it.id not in covered
    ]


def monitor(
    cfg: Config,
    state: State,
    *,
    agent: str = "",
    now: float | None = None,
    live: dict | None = None,
    bugs: frozenset[str] | None = None,
    in_cycle: set[str] | None = None,
    cycles=None,
    scope: set[str] | None = None,
    admission=None,
) -> list[Act]:
    """The native coordinator's next actions (`Act`), most valuable first.

    `fill_order` answers *which ready item to claim next*; this is its loop
    counterpart, *what to do next at all*. It MONITORS the implement status the log
    holds and derives the ACTIONS that resume the loop, once, in code — the monitor
    the harness cron used to substitute for:

      1. ``recover``  -- an INTERRUPTED item (RUNNING with no live lease): `action_row`
         emits the bounded route, `ddflow claim <id>` for missing/same-holder work or
         `ddflow recover --item <id> --adopt` for a foreign lease, before new work starts;
      2. ``complete`` -- an item that merged but was never completed: `ddflow complete
         <id>` records it, releasing what its open state still holds;
      3. ``resume``   -- a clean paused item in the ready set: claim its preserved branch
         and continue the recorded gates rather than treating its checkpoint as new work;
      4. ``fill``     -- a ready item in `fill_order` order, one claim each.

    Refill — how many lanes exist, and when the loop's next wave runs — is advised
    here and performed by the control session (decision D-autodrive-answers; a
    mechanical actor that launches agents unattended is later and belongs to
    P-daemon): this is a
    pure derivation of the action list, with no daemon and no timer of its own, so any
    trigger (a cron line, `/implement`, a session start) drives the same loop
    (decision D-sched-no-daemon-r2). Dispatch may compose its reservation hold and
    flow-state parallelism decision with item/phase scope, avoiding a contradictory monitor."""
    now = _CLOCK.wall() if now is None else now
    agent = agent or cfg.agent.id
    live = state.active_leases(now, cfg.lease.grace_s) if live is None else live
    recover: list[Item] = []
    complete: list[Item] = []
    for _iid, it in state.items.items():
        if scope is not None and it.id not in scope:
            continue
        if it.merged_sha and not it.terminal:
            # A merged item is landed-but-unrecorded, never INTERRUPTED: recover is for
            # salvaging a crash's uncommitted work, and a merged item has none left (its
            # work is already in the base). It is `complete`, exactly once.
            complete.append(it)
        elif interrupted(state, it, live):
            recover.append(it)
    acts: list[Act] = []
    for it in fill_order(
        cfg,
        state,
        recover,
        agent=agent,
        now=now,
        live=live,
        bugs=bugs,
        in_cycle=in_cycle,
        cycles=cycles,
    ):
        acts.append(
            Act(
                "recover",
                it.id,
                interrupted(state, it, live),
                holder=it.lease.holder if it.lease else "",
            )
        )
    for it in fill_order(
        cfg,
        state,
        complete,
        agent=agent,
        now=now,
        live=live,
        bugs=bugs,
        in_cycle=in_cycle,
        cycles=cycles,
    ):
        acts.append(Act("complete", it.id, f"merged ({it.merged_sha[:12]}) but not completed"))

    reservation_hold, parallel = admission or (None, None)
    approval_waiters = set(_pending_by_item(state, now)) - {it.id for it in complete}

    def outside_scope(item: Item) -> Blocked | None:
        if scope is not None and item.id not in scope:
            return Blocked(item.id, "scope", "outside this dispatch item/phase")
        if item.id in approval_waiters:
            return Blocked(item.id, "state", "exact operator approval is already pending")
        return reservation_hold(item) if reservation_hold is not None else None

    ready = _unclassified_ready(
        state,
        cfg,
        agent=agent,
        now=now,
        hold=outside_scope,
        parallel=parallel,
        covered={it.id for it in recover + complete},
    )
    for it in fill_order(
        cfg,
        state,
        ready,
        agent=agent,
        now=now,
        live=live,
        bugs=bugs,
        in_cycle=in_cycle,
        cycles=cycles,
    ):
        acts.append(_queue_action(it))
    return [a for a in _with_pending(state, acts, now) if scope is None or a.item in scope]
