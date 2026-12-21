"""The unattended resumer's default adapters and one tick (AD-unattended-resumer).

Reads the RESUME LANES plan (`api.resume_lanes.plan_of`, the pure fold over records ddflow keeps),
the dispatch pause, pending approvals, standing glob waits and the spawn registry; adopts through
`services.lanes.owner.adopt` (a fenced compare-and-swap); relaunches a spawned lane with
`spawn resume` (which refuses a live lane and signals nothing). A lane no backend can relaunch is
adopted and recorded `failed` with the exact launch text, for the control session. Never kills.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core import clock as CK
from ..infra import fsio
from ..services import resume_plan as RP
from ..services import waiting as WT
from ..services.approvals import view as V
from ..services.autodrive import act as ACT
from ..services.autodrive import resume as RS
from ..services.lanes import owner as OW
from ..services.lanes import registry as REG
from . import dispatch_launch as DLAUNCH
from . import resume_lanes as RL
from . import spawn_run as SPAWN
from ._base import folded

KIND = "lane.resume"


class _Registry:
    def __init__(self, repo: Path, log: Any, cfg: Config, st: Any, plan: Any, recovery: Any = None):
        self.repo, self.log, self.cfg, self.st, self.plan, self.recovery = (
            repo,
            log,
            cfg,
            st,
            plan,
            recovery,
        )
        self.here = OW.current_instance(cfg)

    def _own(self, owned: Mapping[str, OW.Owned], lane: str) -> bool:
        rec = owned.get(lane)
        if rec is None:  # no owner on record: a peer would have recorded one
            return True
        if self.here is None or not rec.controller:  # not attributable: fail closed
            return False
        return rec.controller == OW._controller(self.cfg, self.here, rec.clone, rec.harness, lane)

    def facts(self) -> tuple[Sequence[RS.Candidate], RS.World]:
        now, events = CLOCK.wall(), self.log.read_all()
        cfg = self.cfg
        if cfg.recovery.session_start == "off":  # the plan's own switch is independent of this one
            cfg = replace(cfg, recovery=replace(cfg.recovery, session_start="propose"))
        got = RL.plan_of(
            self.repo, self.log, cfg, self.st, events, now, self.plan,
            recovery=self.recovery, show_all=False, directives=False,
        )  # fmt: skip
        owned = OW.latest(events)
        cands = [
            RS.Candidate(r["lane"], r["item"], r["class"], int(r["epoch"]), bool(r["decided"]),
                         self._own(owned, r["lane"]))
            for r in got["rows"]
        ]  # fmt: skip
        cands += self._failed_launches(events, owned, {c.lane for c in cands})
        running = {e.lane for e in REG.entries(self.repo) if REG.live(e, now)}
        cands = [c for c in cands if c.lane not in running]  # a live supervisor is never relaunched
        paused = DLAUNCH._verified_pause_state(self.log)
        approvals = frozenset(self._approval_items(now))
        held = {w.item: ", ".join(w.globs) for w in WT.waiters(self.st, self.cfg, now)}
        live = self._live_count(now)
        attempts: dict[str, list[float]] = {}
        for e in events:
            if (
                e.kind == KIND
                and e.data.get("actor") == ACT.ACTOR
                and e.data.get("outcome") in ("started", "failed")
            ):
                attempts.setdefault(str(e.data.get("lane")), []).append(CK.epoch(e.ts))
        return cands, RS.World(
            now, live, paused is not False, frozenset(), approvals, held,
            {k: tuple(v) for k, v in attempts.items()},
        )  # fmt: skip

    def _failed_launches(
        self, events: Sequence[Any], owned: Mapping[str, OW.Owned], seen: set[str]
    ) -> list[RS.Candidate]:
        """A lane this tick adopted whose launch failed is now owned by this session, so the plan no
        longer lists it: it stays a candidate (same class, current epoch) until its retry budget ends."""
        last: dict[str, Any] = {}
        for e in events:
            if (
                e.kind == KIND
                and e.data.get("actor") == ACT.ACTOR
                and e.data.get("outcome") != "skipped"
            ):
                last[str(e.data.get("lane"))] = e
        out = []
        for lane, e in last.items():
            item = self.st.items.get(str(e.data.get("item")))
            rec = owned.get(lane)
            if (
                e.data.get("outcome") != "failed"
                or lane in seen
                or rec is None
                or item is None
                or item.terminal
                or OW.beat(self.st, rec, lane) > CK.epoch(e.ts)  # alive since the failure
            ):
                continue
            out.append(
                RS.Candidate(
                    lane,
                    item.id,
                    str(e.data.get("class") or RP.DEAD_OWNER_ORPHAN),
                    rec.epoch,
                    True,
                    self._own(owned, lane),
                )
            )
        return out

    def _approval_items(self, now: float) -> list[str]:
        out = []
        for row in V.waiting_for_a_person(self.st, now):
            try:
                canon = json.loads(str(row.get("canon") or "{}"))
            except (TypeError, ValueError):
                canon = {}
            item = str(canon.get("item") or "") if isinstance(canon, dict) else ""
            out.append(item or str(row.get("subject") or ""))
        return out

    @contextlib.contextmanager
    def exclusive(self) -> Iterator[bool]:
        held = contextlib.ExitStack()
        try:  # only the ACQUISITION may time out here; an error in the body is the caller's
            held.enter_context(
                fsio.file_lock(self.repo / DLAUNCH.LOCK, self.cfg.dispatch.launch_lock_wait_s)
            )
        except fsio.LockTimeout:
            yield False
            return
        with held:
            yield True

    def _live_count(self, now: float) -> int:
        """Lanes running now: spawned lanes with a live supervisor, and every other holder of a live
        lease (a harness-native lane has no spawn entry but holds a lease), each counted once."""
        names = {e.lane for e in REG.entries(self.repo) if REG.live(e, now)}
        grace = self.cfg.lease.grace_s
        names |= {
            it.lease.holder
            for it in self.st.items.values()
            if it.lease and it.lease.live(now, grace)
        }
        return len(names)

    def paused(self) -> bool:
        return DLAUNCH._verified_pause_state(self.log) is not False

    def live(self) -> int:
        """Read fresh: another controller may have started a lane since `facts`."""
        self.st = folded(self.log)
        return self._live_count(CLOCK.wall())

    def adopt(self, lane: str, epoch: int) -> tuple[bool, str]:
        got = OW.adopt(
            self.log, self.cfg, lane, self.here, epoch=epoch, st=self.st, now=CLOCK.wall()
        )
        return got.ok, got.why


class _Launcher:
    def __init__(self, repo: Path, agent: str):
        self.repo, self.agent = repo, agent

    def launch(self, lane: str, item: str) -> tuple[bool, str]:
        if REG.read(self.repo, lane) is None:  # no spawned lane: a harness-native agent
            return False, f"adopted; start it with: DDFLOW_AGENT={lane} ddflow lanes brief {lane}"
        out = SPAWN.resume(self.repo, lane, agent=self.agent)
        return out.exit == 0, (out.reason or "")


class _Ledger:
    def __init__(self, log: Any, session: str):
        self.log, self.session = log, session

    def record(self, row: Mapping[str, Any]) -> None:
        self.log.append(KIND, self.session, {**row, "session": ""})


def tick(
    repo: Path, log: Any, cfg: Config, st: Any, plan: Any, *, agent: str = "", recovery: Any = None
) -> list[RS.Verdict]:
    """One autodrive resume tick under ``[autodrive] resume``; `off` reads nothing."""
    policy = RS.Policy.of(cfg)
    if policy.mode == "off":
        return []
    return ACT.run(
        _Registry(repo, log, cfg, st, plan, recovery),
        _Launcher(repo, agent),
        _Ledger(log, agent),
        CLOCK,
        policy,
    )
