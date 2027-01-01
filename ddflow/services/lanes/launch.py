"""Start a swarm lane from an approved template (SW-launch, D-swarm-answers Q2, Q6).

One call, in a fixed order, and a refusal at any step starts nothing:

1. ``[swarm] launch_enabled``; 2. the template is valid and within ``launch_max_budget_usd``;
3. a PERSON approved the template at its current digest; 4. the scheduler's hard constraints
(``score.refusals``: needs, glob overlap, ``max_lanes``, ``family_cap``, trust, independence)
and the estimated cost against the template's budget; 5. the Tier-0 seed pack
(``seedpack.Knobs.from_config`` and ``from_state``) becomes the lane's prompt; 6. the lane is
prepared in its private home (``prepare.resolve``: a registered extension such as opencode/kilo,
else any harness whose descriptor has a [headless] launch template; a hook plugin's own consent is
asked there) and its hook level must reach the template's ``min_hooks``; 7. the Lane contract's
``start``; 8. one audit note.

No daemon: the scheduler tick calls this. No model is reached here; ``binary`` and the driver are
injectable so a test runs a stub. Approval is only ever read (``launch_template.approved``).

Admission is the ESTIMATE only: nothing here stops the lane afterwards. That is the runtime half
(``ddflow.services.lanes.budgetstop``): the supervisor interrupts a launched lane once its usage
events reach ``budget_usd``, gated on ``[swarm] budget_stop_enabled`` (which this audit note
records so the launch itself says whether the cap will be enforced).
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...config import Config
from .. import lane_iolog_view as IV
from .. import modelreg
from ..lane_driver import LaneHandle, Result, driver_for
from ..sessions import new_session_id
from ..sessions._caller import LAUNCHER
from ..swarm import conformance_io as CIO
from ..swarm import dispatch as D
from ..swarm import lanehooks as LH
from ..swarm import score
from ..swarm import seedpack as SP
from ..swarm.score_config import Weights
from . import capacity as CAPACITY
from . import ended as EN
from . import endpoint as EP
from . import gate_preflight as GP
from . import launch_template as T
from . import opencode as OC
from . import prepare as PR

NOTE_SOURCE = "lane-launch"


@dataclass(frozen=True)
class Refused:
    """Nothing was started. ``consent`` is set when a person's approval is what is missing."""

    reasons: tuple[str, ...]
    consent: T.Consent | LH.Consent | None = None


@dataclass(frozen=True)
class Launched:
    template: T.Template
    handle: LaneHandle
    prep: Any  #: ``opencode.LanePrep`` or ``prepare.Prep``: binary, spec, hooks, home, level
    driver: Any
    decision_note: str
    seed_dropped: tuple[str, ...] = ()
    slots: contextlib.ExitStack = field(default_factory=contextlib.ExitStack, repr=False)
    #: the endpoint slots held for the lane's lifetime: open while the lane runs. The caller
    #: closes it (``Launched.release()``) after the lane stops, which frees the endpoint for
    #: the next lane; nothing here closes it and it never releases on garbage collection.

    def end_record(
        self,
        append: Any,
        cfg: Config,
        *,
        lane: str,
        item: str,
        events: Any = (),
        signals: Any = (),
        detail: str = "",
    ) -> dict[str, Any] | None:
        """Write the run's ONE ``lane.ended`` event (``append(kind, subject, data)`` is the
        log's), from the driver's status and the canonical ``events`` the supervisor read;
        ``signals`` are what only it knows (``ended.SIGNALS``). None when ``[lanes] end_record``
        is off. Call it once, after the lane stopped."""
        t = self.template
        status = self.driver.status(self.handle)  # the exit frame of the io log is written here
        self._anchor(append, lane, item)
        return EN.record(
            append,
            cfg,
            lane=lane,
            item=item,
            status=status,
            harness=t.harness,
            model=t.model,
            route=t.route,
            usage=EN.usage_of(events, cfg.lanes.end_model_patterns),
            signals=signals,
            detail=detail,
        )

    def _anchor(self, append: Any, lane: str, item: str) -> None:
        """Record the head of the lane's io log in the committed log (``lane_iolog_view.anchor_text``),
        so a log whose tail was cut off is caught by ``ddflow lanes log --check``. Nothing when the
        lane kept no log; a failure to write it never loses the end record."""
        io = getattr(self.handle, "iolog", None)
        if io is None:
            return
        seq, h = io.head()
        if seq:
            with contextlib.suppress(Exception):
                append(
                    "session.note",
                    item,
                    {
                        "text": IV.anchor_text(lane, seq, h, CLOCK.wall()),
                        "item": item,
                        "source": IV.ANCHOR_SOURCE,
                    },
                )

    def release(self) -> None:
        """Free the held endpoint slots (idempotent). Call after the lane stops and its
        cleanup ends, so the endpoint can admit the next lane."""
        self.slots.close()


@dataclass(frozen=True)
class Request:
    template: T.Template
    item: str
    agent: str  #: the lane's own identity
    repo: Path
    worktree: Path
    home: Path
    state: Any  #: folded event log (approvals, item, decisions)
    cat: modelreg.Catalog
    world: score.World  #: the scheduler's snapshot of live lanes: the caps are judged on it
    cfg: Config = field(default_factory=Config)
    est_in: int = 0
    est_out: int = 0
    handoff: str = ""
    handoff_by: str = ""
    binary: OC.Binary | None = None
    log: Any = None  #: an event log to write the audit note to; None writes none
    session: str = ""  #: re-invoke this agent session ([headless].resume_flag); "" = a fresh run
    #: the caller's task text: a resumed session's whole prompt; a fresh run gets it after the seed
    resume_prompt: str = ""
    gate_probes: Any = None  #: `gateroutes.Probes` for the gate preflight; None = the real ones


def _check_template(t: T.Template, cfg: Config, root: Path | None = None) -> list[str]:
    out = T.problems(t, root)
    cap = cfg.swarm.launch_max_budget_usd
    if cap > 0 and t.budget_usd > cap:
        out.append(f"template budget_usd {t.budget_usd} is above launch_max_budget_usd {cap}")
    return out


def conformance_level(
    repo: Path, agent: str, *, max_age_s: int = 0, now: float | None = None
) -> int:
    """The lane's measured conformance level, 0 when no run has graded it yet or its report
    is older than ``max_age_s`` (``conformance.max_age_s``: an expired run admits at no level).
    ``now`` defaults to the wall clock."""
    report = CIO.load(repo, agent)
    if report is None:
        return 0
    at = CLOCK.wall() if now is None else now
    if max_age_s and at - report.at > max_age_s:
        return 0
    return report.level


def resolved_pools(
    cat: modelreg.Catalog,
    route: str,
    model: str,
    default_slots: int,
    external: Mapping[str, int] | None = None,
) -> tuple:
    """The endpoint `Pool` objects a lane on ``route`` takes (its own pool only; task
    ``--resources`` pools are the task's, not a lane's). Empty when the route is unreadable."""
    ep = EP.resolve(cat, route, model, require_tools=False)
    if isinstance(ep, EP.Result):
        return ()
    return CAPACITY.pools_for(ep, default_slots, {}, external=external)


def endpoint_pools(
    cat: modelreg.Catalog,
    route: str,
    model: str,
    default_slots: int,
    directory: Path | str | None = None,
    external: Mapping[str, int] | None = None,
) -> tuple:
    """The endpoint pool headroom a lane on ``route`` needs now: the route's ``concurrency``
    (or ``default_slots``) against the slots busy in ``directory`` (the host slot dir when
    None). Empty when the route cannot be read."""
    pools = resolved_pools(cat, route, model, default_slots, external)
    return CAPACITY.view(pools, CAPACITY.busy_counts(pools, directory)) if pools else ()


def _constraints(req: Request, w: Weights) -> list[str]:
    """The scheduler's hard constraints, judged on the same lane as dispatch builds it.

    The lane is built through `dispatch.lane_of`, so launch scores under the catalog's
    VENDOR (``family_for``), not the template's family id (B60ff757d13), and enforces the
    catalog's window: a lane whose token estimate does not fit its served window is refused
    here exactly as dispatch would refuse it for the next item. The template's own price is
    the budget's source (a person approved it); the catalog price ``lane_of`` falls back to
    is a dispatch term, not the launch budget."""
    t, item = req.template, req.state.items[req.item]
    sc_item = score.Item(
        id=item.id,
        kind=getattr(item, "kind", "task") or "task",
        globs=tuple(item.globs),
        needs=tuple(item.needs),
        est_in=req.est_in,
        est_out=req.est_out,
    )
    lane = D.lane_of(
        req.agent,
        D.LaneSource(
            t,
            D.catalog_facts(req.cat, t),
            True,  # trust_declared: a trust tier only gates `gaps`, not the lane itself
            True,  # approved: launch() already checked T.approved before the constraints
            level=conformance_level(
                req.repo, req.agent, max_age_s=req.cfg.swarm.conformance_max_age_s
            ),
            pools=endpoint_pools(
                req.cat,
                t.route,
                t.model,
                req.cfg.lanes.endpoint_slots,
                external=req.cfg.lanes.external_consumers,
            ),
        ),
    )
    out = score.refusals(sc_item, lane, req.world, w)
    if not t.local and (t.price_in is None or t.price_out is None):
        out.append("the budget cannot be enforced: the template has no verified price")
    elif (
        (cost := score.est_cost(sc_item, lane)) is not None and cost > t.budget_usd and not t.local
    ):
        out.append(f"estimated cost {cost:.4f} USD is above the template budget {t.budget_usd}")
    return out


def _start(req: Request, t: T.Template, drv: Any, spec: Any) -> tuple[Any, contextlib.ExitStack]:
    """Hold the endpoint's slots for the lane's lifetime then start it. The returned stack
    stays OPEN (the slots live until the caller closes it after the lane stops); TimeoutError
    when the endpoint pool cannot fit the lane before ``slot_wait_s``. A start failure beyond
    the wait still releases the slots taken before it propagates."""
    slots = contextlib.ExitStack()
    slots.enter_context(
        CAPACITY.acquire(
            resolved_pools(
                req.cat,
                t.route,
                t.model,
                req.cfg.lanes.endpoint_slots,
                req.cfg.lanes.external_consumers,
            ),
            req.cfg.lanes.slot_wait_s,
        )
    )
    try:
        return drv.start(spec), slots
    except BaseException:
        slots.close()
        raise


def _watch_head(req: Request, handle: Any) -> None:
    """While the lane runs, record the head of its io log in the committed log every
    ``[lane_io] anchor_interval_s`` seconds (the end of the lane records the last one): a crash or a
    restart leaves a recent pointer, so a tail cut off afterwards is detectable."""
    io = getattr(handle, "iolog", None)
    if io is None or req.log is None:
        return

    def note(seq: int, digest: str) -> None:
        with contextlib.suppress(
            Exception
        ):  # as the end record's: a note that fails loses nothing else
            req.log.append(
                "session.note",
                req.item,
                {
                    "text": IV.anchor_text(req.agent, seq, digest, CLOCK.wall()),
                    "item": req.item,
                    "source": IV.ANCHOR_SOURCE,
                },
            )

    io.set_anchor(note, float(req.cfg.lane_io.anchor_interval_s))


def declared_model(t: T.Template, prep: Any) -> str:
    """The author model the launcher chose for the lane: what the harness was told to serve
    (``endpoint.model`` / ``prep.model``: the route's served model, already overridden by the
    template's own ``model``), else the template's model, else its family name. "" only when the
    template names none of them: an honest unknown, as a hand-started session without a model."""
    ep = getattr(prep, "endpoint", None)
    return str(getattr(ep, "model", "") or getattr(prep, "model", "") or t.model or t.family or "")


class _Failures(contextlib.AbstractContextManager):
    """Swallow any ordinary ``Exception`` of the block and keep it (``BaseException``s such as
    KeyboardInterrupt pass through), so a failure can be reported without a broad ``except``."""

    def __init__(self) -> None:
        self.errors: list[Exception] = []

    def __exit__(self, kind: Any, exc: Any, tb: Any) -> bool:
        if isinstance(exc, Exception):
            self.errors.append(exc)
            return True
        return False


def _declare_author(req: Request, t: T.Template, prep: Any) -> str:
    """`_write_author`, but ANY failure is an audit note, never a lost lane handle. Returns
    the failure (``Type: text``) or "": the launch's decision note carries it too, for the
    case where the store that failed cannot take the audit note either."""
    failed = _Failures()
    with failed:
        _write_author(req, t, prep)
    for e in failed.errors:
        with contextlib.suppress(Exception):
            _audit(req, f"lane.author_undeclared {type(e).__name__}: {str(e)[:200]}")
    return "; ".join(f"{type(e).__name__}: {str(e)[:200]}" for e in failed.errors)


def _write_author(req: Request, t: T.Template, prep: Any) -> None:
    """Write the lane's own ``session.started`` naming the model and family the launcher chose,
    as the LANE's agent (the launching controller is another identity). Hook sessions the
    harness opens later name no author and do not hide it (`names_no_author`).

    Ports and adapters: the store is the event-log port already reached through ``req.log`` (no
    new port; a fake log with ``append`` suffices), the session id comes from the existing
    ``services.sessions.new_session_id``, and this is service-layer code beside ``_audit``."""
    log = req.log
    if log is None:
        return
    lane_log = log
    if getattr(log, "agent_id", req.agent) != req.agent:
        if not (hasattr(log, "root") and hasattr(log, "log_cfg")):
            raise ValueError("the log cannot be reopened as the lane's agent")  # never misattribute
        lane_log = type(log)(log.root, req.agent, log_cfg=log.log_cfg)
    sid = new_session_id(req.cfg)
    lane_log.append(
        "session.started",
        sid,
        {
            "model": declared_model(t, prep),
            "family": t.family,
            "tool": LAUNCHER,
            "harness": t.harness,  # the lane's, not the one this launcher runs in
            "cwd": str(req.worktree),
        },
    )


def _audit(req: Request, text: str) -> None:
    if req.log is not None:
        req.log.append(
            "session.note", req.item, {"text": text, "item": req.item, "source": NOTE_SOURCE}
        )


def _prepare(req: Request, ext: PR.Extension, binary: OC.Binary, prompt: str) -> Any:
    """The lane prepared in its private home and its gates checked there (`_gates_checked`), or
    ``Refused`` (the files written are removed).

    A route whose tool_call is only `unverified` must still launch: refusing it here leaves the
    operator-run probe that verifies tool calling (endpoint.probe_plan) with no lane to set up
    (Bc64f9048f5). The prepare resolves the route with ``require_tools=False``: it only means "do
    not require tool calling to be VERIFIED"; the route still renders with tool_call off until
    that probe records the fact, so it never pilots an unproven tool call."""
    t = req.template
    prep = ext.prepare(
        PR.PrepareRequest(
            harness=t.harness,
            cat=req.cat,
            route=t.route,
            repo=req.repo,
            worktree=req.worktree,
            home=req.home,
            agent=req.agent,
            prompt=prompt,
            item=req.item,
            state=req.state,
            model=t.model,
            cfg=req.cfg,
            binary=binary,
            template=t,
            session=req.session,
        )
    )
    if isinstance(prep, LH.Consent):
        ext.cleanup(req.home)
        return Refused((f"the lane's hook plugin needs a person's approval: {prep.how}",), prep)
    if isinstance(prep, Result):
        ext.cleanup(req.home)
        return Refused((f"{prep.status}: {prep.detail}",))
    if T.HOOK_LEVELS.index(prep.level) < T.HOOK_LEVELS.index(t.min_hooks):
        ext.cleanup(req.home)
        return Refused(
            (f"hook level {prep.level!r} is below the template's min_hooks {t.min_hooks!r}",)
        )
    return _gates_checked(req, ext, prep)


def _gates_checked(req: Request, ext: PR.Extension, prep: Any) -> Any:
    """``prep`` pointed at the operator's store of each gate tool and with the gate preflight's
    notes, or ``Refused`` naming every gate that would be unavailable for this lane
    (``[lanes] gate_preflight``; the lane's files are removed). Before anything is started."""
    if getattr(prep, "edit_only", False):  # a confined lane runs no gate: nothing to preflight
        note = "gate preflight: not run, an edit-only lane runs no gate"
        return replace(prep, notes=(*prep.notes, note))
    gates = GP.gate_ids(req.state, req.item, req.cfg, req.repo)
    prep = GP.share_stores(prep, req.repo, gates)
    verdict = GP.check(
        prep,
        req.repo,
        req.worktree,
        gates,
        req.cfg,
        author=declared_model(req.template, prep),
        probes=req.gate_probes,
    )
    if verdict.refusal:
        ext.cleanup(req.home)
        return Refused(verdict.refusal)
    return replace(prep, notes=(*getattr(prep, "notes", ()), *verdict.notes))


def _prompt(req: Request, cfg: Config) -> tuple[Any, str]:
    """(the item's seed, the prompt sent): a resumed session gets its resume prompt, not the seed;
    a fresh run gets the seed, then the task its caller gave (unfenced: it is an instruction)."""
    seed = SP.build(
        SP.from_state(
            req.state, req.repo, req.item, handoff=req.handoff, handoff_by=req.handoff_by
        ),
        SP.Knobs.from_config(cfg),
    )
    if req.session and req.resume_prompt:
        return seed, req.resume_prompt
    task = req.resume_prompt
    told = f"\n## task from your coordinator\n{task}" if task.strip() else ""
    return seed, SP.render(seed) + told


def _decision_note(req: Request, prep: Any, seed: Any, undeclared: str) -> str:
    """The ``lane.launched`` note: what was admitted and how it was prepared (no secrets)."""
    t = req.template
    return json.dumps(
        {
            "template": t.name,
            "digest": t.digest(),
            "harness": f"{prep.binary.name} {prep.binary.version or 'unread'}",
            "family": t.family,
            "agent": req.agent,
            "hooks": prep.level,
            "budget_usd": t.budget_usd,
            "budget_stop_enabled": req.cfg.swarm.budget_stop_enabled,
            "seed_dropped": list(seed.dropped),
            **({"author_undeclared": undeclared} if undeclared else {}),
            **({"resumed_session": req.session} if req.session else {}),
            **({"prep_notes": list(prep.notes)} if getattr(prep, "notes", ()) else {}),
        },
        sort_keys=True,
    )


def launch(req: Request) -> Launched | Refused:
    t, cfg = req.template, req.cfg
    if not cfg.swarm.launch_enabled:
        return Refused(("lane launching is off: set [swarm] launch_enabled",))
    if bad := _check_template(t, cfg, req.repo):
        return Refused(tuple(f"template {t.name}: {b}" for b in bad))
    verdict = T.approved(req.state, t)
    if not verdict.ok:
        return Refused((verdict.reason,), T.consent(t))
    if (plugin_missing := LH.missing_consent(t.harness, req.state)) is not None:
        return Refused(
            (f"the lane's hook plugin needs a person's approval: {plugin_missing.how}",),
            plugin_missing,
        )
    if req.item not in req.state.items:
        return Refused((f"no such item {req.item!r}",))
    if why := _constraints(req, Weights.from_config(cfg)):
        return Refused(tuple(why))
    ext = PR.resolve(t.harness, req.repo)
    if isinstance(ext, Result):
        return Refused((f"{ext.status}: {ext.detail}",))
    binary = req.binary if req.binary is not None else ext.select(t.harness, req.repo)
    if isinstance(binary, Result):
        return Refused((f"{binary.status}: {binary.detail}",))
    if binary.name != t.harness:
        return Refused(
            (f"binary {binary.name!r} is not the approved template's harness {t.harness!r}",)
        )
    seed, prompt = _prompt(req, cfg)
    prep = _prepare(req, ext, binary, prompt)
    if isinstance(prep, Refused):
        return prep
    drv = driver_for(ext.transport)
    if isinstance(drv, Result):
        ext.cleanup(req.home)
        return Refused((f"{drv.status}: {drv.detail}",))
    # hold the endpoint's slots for the lane's lifetime: the slot locks the scheduler probes
    # are held while the lane runs (until the caller closes ``Launched.slots`` after the lane
    # stops), so a full endpoint refuses the next lane instead of oversubscribing it. An
    # unreadable route has no pool to hold.
    try:
        h, slots = _start(req, t, drv, prep.spec)
    except TimeoutError as e:  # the endpoint pool could not fit this lane before the wait
        ext.cleanup(req.home)
        return Refused((f"endpoint slot: {e}",))
    if isinstance(h, Result):
        slots.close()
        ext.cleanup(req.home)
        return Refused((f"{h.status}: {h.detail}",))
    _watch_head(req, h)
    undeclared = _declare_author(req, t, prep)
    note = _decision_note(req, prep, seed, undeclared)
    try:
        _audit(req, f"lane.launched {note}")
    except Exception as e:  # the lane runs: report it, never lose the handle
        note = json.dumps({**json.loads(note), "audit_error": type(e).__name__}, sort_keys=True)
    return Launched(t, h, prep, drv, note, seed.dropped, slots)
