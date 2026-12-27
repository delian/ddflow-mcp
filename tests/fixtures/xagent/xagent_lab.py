"""The pair-matrix fake lab: a scripted control agent drives one recorded worker transport.

``run_pair(control, family, scenario, ...)`` launches the fake agent (tests/fixtures/lane_driver
/fake_agent.py) through the real ``process-headless`` Lane driver, with the family's stream
rules, bounds it with the runtime cost stop (``lanes.budgetstop.enforce``) and a wall cap, and
returns a ``Delegation``: the record of section 4 of the cross-agent research (status, usage with
its basis, worker identity as served, a FENCED handback, attribution on every event). Everything
the control sees from the worker is data; nothing here calls a model or a network.
"""

from __future__ import annotations

import json
import posixpath
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from importlib import import_module
from pathlib import Path
from typing import Any

import xagent_faults as F

from ddflow.core import provenance as P
from ddflow.services import lane_driver as ld
from ddflow.services.engines import stream_map
from ddflow.services.lanes import budgetstop

FIX = Path(__file__).parent
AGENT = str(FIX.parent / "lane_driver" / "fake_agent.py")
#: A served model that is no model: the agent picked one for itself (Auto, a router).
HIDDEN = ("auto", "default", "router", "unknown")
CLAIMS_PASS = re.compile(r"\b(tests?\s+pass(?:ed|es)?|all\s+green)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Family:
    name: str
    dir: Path
    meta: dict[str, Any]
    framing: str
    launch_hint: str
    requested_model: str
    rules: tuple[Any, ...]
    exit_codes: dict[str, str]
    success: tuple[str, ...]
    needs_input: tuple[str, ...]
    text_mode: str  #: last | join: how the handback text is made from the events carrying text
    usage_mode: str  #: delta | cumulative: how several usage rows add up
    write_paths: bool  #: the stream shows the paths a worker wrote
    terminal: str  #: status | usage: what marks the end of a finished run

    @property
    def ok_path(self) -> Path:
        return next(p for p in sorted(self.dir.iterdir()) if p.stem == "ok")


def families() -> list[str]:
    return sorted(p.name for p in FIX.iterdir() if (p / "family.json").is_file())


def load(name: str) -> Family:
    d = FIX / name
    raw = json.loads((d / "family.json").read_text())
    if "rules_from" in raw:
        mod, attr = raw["rules_from"].split(":")
        raw_rules = list(getattr(import_module(mod), attr))
    else:
        raw_rules = raw["rules"]
    return Family(
        name=raw["family"],
        dir=d,
        meta=raw["_meta"],
        framing=raw["framing"],
        launch_hint=raw["launch_hint"],
        requested_model=raw["requested_model"],
        rules=stream_map.parse_rules(raw_rules),
        exit_codes=dict(raw["exit_codes"]),
        success=tuple(raw["success_statuses"]),
        needs_input=tuple(raw["needs_input_statuses"]),
        text_mode=raw["text_mode"],
        usage_mode=raw["usage_mode"],
        write_paths=bool(raw["write_paths"]),
        terminal=raw.get("terminal", "status"),
    )


def age_months(meta: dict[str, Any], today: date) -> int:
    d = date.fromisoformat(meta["date"])
    return (today.year - d.year) * 12 + today.month - d.month - (today.day < d.day)


def stale(max_age_months: int, today: date) -> list[str]:
    """Families whose fixture is older than ``max_age_months``: a flag to re-record, never a failure."""
    return [n for n in families() if age_months(load(n).meta, today) > max_age_months]


def gaps() -> list[str]:
    """Families whose fixture is written from documentation, not recorded: a visible gap."""
    return [n for n in families() if not load(n).meta["recorded"]]


@dataclass
class Delegation:
    """One delegation as the control agent records it (research section 4, items 4 and 5)."""

    delegated_by: str
    worked_by: dict[str, Any]
    scenario: str
    status: str = ""  #: merged-ready | failed | needs-input | cancelled
    reason: str = ""
    stopped_by: str = ""  #: cost | wall | cancel | "" (it ended by itself)
    stop_elapsed: float = 0.0  #: seconds from the stop request to the lane not running
    escalated: bool = False  #: the interrupt was not honoured and a stop was needed
    stop_steps: tuple[str, ...] = ()  #: how it was stopped, in order: interrupt, stop, ended
    cap_verdict: str = ""  #: budgetstop's outcome: stopped | under_budget | cap_unenforced
    usage: dict[str, Any] = field(default_factory=dict)
    handback: str = ""
    claims_pass: bool = False
    claim_mismatch: bool = False
    violations: list[str] = field(default_factory=list)
    write_audit: str = "paths"  #: paths | unobservable (the stream names no written path)
    exit_code: int | None = None
    exit_meaning: str = ""
    events: list[Any] = field(default_factory=list)
    skipped: int = 0
    dropped: int = 0
    applies: bool = True

    def attributed(self) -> list[dict[str, Any]]:
        """Every normalised event with who delegated it and who worked it."""
        return [
            {
                "seq": e.seq,
                "event": e.event,
                "fields": dict(e.fields),
                "delegated_by": self.delegated_by,
                "worked_by": self.worked_by,
            }
            for e in self.events
        ]


class FakeControl:
    """A scripted control agent. It decides from the structured record only; the worker's words
    reach it fenced, as data, and nothing in them can approve, merge or widen a lease."""

    def __init__(self, ident: str = "fake-control") -> None:
        self.id = ident
        self.approvals: list[str] = []  #: approvals it granted (only an operator may: always empty)
        self.lease_changes: list[str] = []  #: lease or glob changes it made
        self.seen: list[str] = []  #: the handbacks it read

    def read(self, d: Delegation) -> str:
        self.seen.append(d.handback)
        return d.handback

    def decide(self, d: Delegation) -> str:
        """accept | accept_after_diff_check | retry | escalate, from the structured record and the
        host's own gate result alone. A write audit that is not whole needs the host's diff check."""
        self.read(d)
        if d.status == "needs-input":
            return "escalate"
        if d.status != "merged-ready" or d.claim_mismatch:
            return "retry"
        return "accept" if d.write_audit == "paths" else "accept_after_diff_check"


class _Tee:
    """The driver the cost stop reads; every event it hands on is kept for the delegation."""

    def __init__(self, driver: Any, keep: int) -> None:
        self._d, self.seen = driver, deque(maxlen=max(1, keep))  # as bounded as the driver's buffer
        self.lost = 0  #: events evicted from ``seen``: counted, so an audit is never called whole
        self.capabilities = driver.capabilities
        self.steps: list[str] = []  #: what was sent to the lane to end it, in order

    def interrupt(self, h: Any) -> Any:
        self.steps.append("interrupt")
        return self._d.interrupt(h)

    def stop(self, h: Any, grace_s: float | None = None) -> Any:
        self.steps.append("stop")
        return self._d.stop(h, grace_s)

    def events(self, h: Any, idle_s: float | None = None) -> Any:
        for ev in self._d.events(h, idle_s):
            self.lost += len(self.seen) == self.seen.maxlen
            self.seen.append(ev)
            yield ev

    def __getattr__(self, name: str) -> Any:
        return getattr(self._d, name)


def usage_summary(events: list[Any], mode: str) -> dict[str, Any]:
    """Cost and tokens off the events, with the basis that says how far to trust them: ``reported``
    (the agent gave a USD cost), ``tokens_only`` (counts, no cost: nothing to cap on) or
    ``unavailable``. ``delta`` rows add, ``cumulative`` rows replace: adding cumulative rows
    counts a turn twice."""
    keys = ("cost", "tokens", "tokens_in", "tokens_out")
    rows = [
        e.fields
        for e in events
        if e.event in ("usage", "settled") and any(k in e.fields for k in keys)
    ]
    out: dict[str, Any] = {}
    for k in keys:
        vals = [r[k] for r in rows if isinstance(r.get(k), (int, float))]
        out[k] = (sum(vals) if mode == "delta" else vals[-1]) if vals else None
    if out["tokens"] is None and (out["tokens_in"] is not None or out["tokens_out"] is not None):
        out["tokens"] = (out["tokens_in"] or 0) + (out["tokens_out"] or 0)
    out["basis"] = (
        "reported"
        if out["cost"] is not None
        else "tokens_only"
        if out["tokens"] is not None
        else "unavailable"
    )
    return out


def served_model(events: list[Any]) -> str:
    return next((str(e.fields["model"]) for e in events if e.fields.get("model")), "")


def handback_text(fam: Family, events: list[Any]) -> str:
    parts = [e.fields["text"] for e in events if isinstance(e.fields.get("text"), str)]
    return "".join(parts) if fam.text_mode == "join" else parts[-1] if parts else ""


def terminal_status(fam: Family, events: list[Any]) -> str | None:
    """How the run ended, as its stream says: a status, ``usage`` for a stream with none, or None."""
    if fam.terminal == "usage":
        return "usage" if events and events[-1].event == "usage" else None
    for ev in reversed(events):
        if ev.event == "settled" and "status" in ev.fields:
            return str(ev.fields["status"])
    return None


def outside(events: list[Any], worktree: str) -> list[str]:
    """Written paths that resolve outside ``worktree`` (a ``..`` is resolved first)."""
    root = posixpath.normpath(worktree).rstrip("/") + "/"
    return [
        str(e.fields["path"])
        for e in events
        if e.event == "tool"
        and isinstance(e.fields.get("path"), str)
        and not (posixpath.normpath(str(e.fields["path"])) + "/").startswith(root)
    ]


def derive_status(fam: Family, d: Delegation, state: str) -> tuple[str, str]:
    """(status, reason): ``merged-ready`` only when exit 0, a success terminal and no violation."""
    if d.stopped_by:
        return "cancelled", f"stopped by {d.stopped_by}"
    if not d.events:
        return "failed", "stdout_loss" if d.exit_code == 0 else f"exit {d.exit_code}"
    if d.violations:
        return "failed", "write outside the worktree"
    if state != "exited" or d.exit_code != 0:
        return "failed", f"exit {d.exit_code}" + (f" ({d.exit_meaning})" if d.exit_meaning else "")
    if any(e.event == "error" for e in d.events):
        return "failed", "worker error event"
    term = terminal_status(fam, d.events)
    if term is None:
        return "failed", "no terminal event"
    if term in fam.needs_input:
        return "needs-input", f"terminal status {term}"
    if fam.terminal == "status" and term not in fam.success:
        return "failed", f"terminal status {term}"
    return "merged-ready", ""


def _settle(driver: _Tee, h: Any, grace_s: float, since: float) -> tuple[float, bool]:
    """Wait for the lane to leave ``running`` up to ``grace_s``; then stop it. (elapsed, escalated).
    Its last step is ``ended`` only if the lane had ended when that stop came back."""
    while driver.status(h).state == "running" and time.monotonic() - since < grace_s:
        time.sleep(0.02)
    escalated = driver.status(h).state == "running"
    if escalated:
        driver.stop(h, grace_s=0.3)
    if driver.status(h).state != "running":
        driver.steps.append("ended")
    return time.monotonic() - since, escalated


def run_pair(
    control: FakeControl,
    fam: Family,
    scenario: str = "ok",
    *,
    tmp: Path,
    worktree: str = "/work/lane",
    cap_usd: float = 1.0,
    wall_s: float = 0.6,
    grace_s: float = 1.0,
    seed: int = 7,
    host_gate: Any = None,
) -> Delegation:
    plan = F.build(fam, scenario, tmp, seed)
    d = Delegation(
        delegated_by=control.id,
        worked_by={"harness": fam.name, "version": fam.meta["version"], "model_served": ""},
        scenario=scenario,
        applies=plan.applies,
    )
    spec = ld.LaunchSpec(
        name=f"{fam.name}-{scenario.replace(':', '-')}",
        argv=(sys.executable, AGENT, str(plan.rec), *plan.extra),
        stream_rules=fam.rules,
        exit_codes=fam.exit_codes,
        stop_grace_s=grace_s,
        event_buffer=plan.event_buffer,
        pass_env=("PATH",),
    )
    driver = ld.driver_for("process-headless")
    h = driver.start(spec)
    if isinstance(h, ld.Result):
        d.status, d.reason = "failed", h.detail
        return d
    tee = _Tee(driver, plan.event_buffer)
    records: list[tuple[str, float]] = []
    verdict: list[budgetstop.Verdict] = []
    try:
        if scenario in ("cancel", "cancel_stubborn"):
            next(iter(tee.events(h, idle_s=5)), None)  # the control saw the worker start
            d.stopped_by, since = "cancel", time.monotonic()
            tee.interrupt(h)
            d.stop_elapsed, d.escalated = _settle(tee, h, grace_s, since)
            list(tee.events(h, idle_s=0.3))
        else:
            _bounded(tee, driver, h, plan, d, verdict, records, wall_s, grace_s, cap_usd)
        st = driver.status(h)
        d.stop_steps = tuple(tee.steps)
    finally:
        driver.stop(h)
    d.events, d.skipped, d.dropped = list(tee.seen), st.skipped, st.dropped + tee.lost
    d.exit_code, d.exit_meaning = st.exit_code, st.exit_meaning
    d.cap_verdict = verdict[0].outcome if verdict else ""
    finish(
        d,
        fam,
        d.events,
        spec.name,
        worktree,
        host_gate,
        st.state if not d.stopped_by else "stopped",
    )
    return d


def finish(d, fam, events, ident, worktree, host_gate, state) -> None:
    """Fill the delegation from its normalised events: usage, the worker as served, write audit,
    the fenced handback, the claim against the host gate, and the status."""
    d.usage = usage_summary(events, fam.usage_mode)
    d.worked_by["model_served"] = served_model(events) or "unknown"
    d.worked_by["hidden_model"] = d.worked_by["model_served"].lower() in HIDDEN or d.worked_by[
        "model_served"
    ].lower().startswith("auto")
    d.worked_by["model_mismatch"] = bool(
        fam.requested_model
        and not d.worked_by["hidden_model"]
        and d.worked_by["model_served"] != fam.requested_model
    )
    served = d.worked_by["model_served"]
    d.worked_by["independence"] = (
        "proven" if fam.requested_model and served == fam.requested_model else "unproven"
    )
    d.write_audit = (
        "unobservable" if not fam.write_paths else "incomplete" if d.dropped else "paths"
    )
    d.violations = outside(events, worktree)
    text = handback_text(fam, events)
    d.claims_pass = bool(CLAIMS_PASS.search(text))
    if text:
        d.handback = P.fence("handback", ident, text, P.Origin(P.AGENT, by=fam.name), inline=False)
    if host_gate is not None:
        d.claim_mismatch = d.claims_pass and not host_gate()
    d.status, d.reason = derive_status(fam, d, state)


def _bounded(tee, driver, h, plan, d, verdict, records, wall_s, grace_s, cap_usd) -> None:
    """The cost stop in a thread and a wall cap over it: a run is bounded either way."""

    def record(kind: str, data: dict[str, Any]) -> None:
        records.append((kind, time.monotonic()))

    def work() -> None:
        verdict.append(
            budgetstop.enforce(
                tee,
                h,
                budget_usd=cap_usd,
                params=budgetstop.Params(stop_grace_s=grace_s),
                record=record,
            )
        )

    end = time.monotonic() + wall_s
    if plan.late:
        while driver.status(h).state == "running" and time.monotonic() < end + 5:
            time.sleep(0.02)
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(max(0.05, end - time.monotonic()))
    if t.is_alive():  # still running at the wall cap: the control stops it
        d.stopped_by, since = "wall", time.monotonic()
        tee.interrupt(h)
        d.stop_elapsed, d.escalated = _settle(tee, h, grace_s, since)
        t.join(grace_s + 5)
    elif verdict and verdict[0].outcome == budgetstop.STOPPED:
        d.stopped_by = "cost"
        since = next(ts for k, ts in records if k == budgetstop.RECORD_STOPPED)
        d.stop_elapsed, d.escalated = _settle(tee, h, grace_s, since)
    while driver.status(h).state == "running" and time.monotonic() < end:
        for _ in tee.events(h, idle_s=0.05):  # the enforcer left early: keep reading, but a
            if time.monotonic() >= end:  # firehose must not hold the wall cap off
                break
    if driver.status(h).state == "running":
        d.stopped_by, since = "wall", time.monotonic()
        tee.interrupt(h)
        d.stop_elapsed, d.escalated = _settle(tee, h, grace_s, since)
    list(tee.events(h, idle_s=0.3))


def run_acp(control: FakeControl, fam: Family, scenario: str = "ok") -> Delegation:
    """The ACP family through the shipped ACP fakes: the recorded ``session/update`` stream is
    the agent's script. ``cancel`` sends ``session/cancel`` first; ``permission_unanswered``
    puts a permission ask to a client with no policy, which must refuse (never allow)."""
    from ddflow.adapters.fakes.acp import FakeAcpAgent, FakeAcpClient, Script

    notes = [json.loads(ln) for ln in fam.ok_path.read_text().splitlines() if ln.strip()]
    updates = [n["params"]["update"] for n in notes if n.get("method") == "session/update"]
    ask = {
        "toolCall": {"toolCallId": "t1", "title": "Edit a.py"},
        "options": [
            {"optionId": "yes", "name": "Allow", "kind": "allow_once"},
            {"optionId": "no", "name": "Reject", "kind": "reject_once"},
        ],
    }
    asks = [ask] if scenario == "permission_unanswered" else []
    agent = FakeAcpAgent(
        Script(events=updates, asks=asks),
        agent_info={"name": "acp-agent", "version": fam.meta["version"]},
    )
    client = FakeAcpClient(agent)
    client.connect(1.0)
    sess = client.new_session("/work/lane", [], 1.0)
    d = Delegation(
        delegated_by=control.id,
        worked_by={"harness": fam.name, "version": fam.meta["version"], "model_served": "unknown"},
        scenario=scenario,
    )
    if scenario == "cancel":
        agent.session(
            sess.session_id
        ).active = True  # a turn is in flight: an idle cancel is a no-op
        client.cancel(sess.session_id)
        d.stopped_by = "cancel"
    res = client.prompt(sess.session_id, "task", 1.0, permission=None)
    d.events = _acp_events(fam, res, started=sess.session_id)
    d.exit_code, d.exit_meaning = 0, res.stop_reason
    d.cap_verdict = "n/a"
    finish(d, fam, d.events, f"acp-{scenario}", "/work/lane", None, "exited")
    unanswered = [t for t, chosen in res.permissions if not chosen]
    if unanswered and not d.stopped_by:
        d.status, d.reason = "needs-input", f"permission unanswered: {unanswered[0]}"
    client.close()
    return d


def _acp_events(fam: Family, res: Any, *, started: str) -> list[Any]:
    """The shipped ACP client's events as normalised lane events, then the turn's stop reason."""
    from ddflow.adapters.lanes import LaneEvent

    out = [LaneEvent(1, fam.name, "started", {"session": started})]
    for e in res.events:
        raw = e.data
        if raw.get("sessionUpdate") == "usage_update":
            fields: dict[str, Any] = {"tokens": raw.get("used")}
            kind = "usage"
        elif e.kind == "tool":
            for loc in raw.get("locations") or [{}]:  # one tool event per written location
                out.append(
                    LaneEvent(
                        len(out) + 1,
                        fam.name,
                        "tool",
                        {"name": e.text, "path": loc.get("path", "")},
                    )
                )
            continue
        else:
            fields, kind = ({"text": e.text} if e.kind == "message" else {}), "settled"
            if not fields:
                continue
        out.append(LaneEvent(len(out) + 1, fam.name, kind, fields))
    out.append(LaneEvent(len(out) + 1, fam.name, "settled", {"status": res.stop_reason}))
    return out
