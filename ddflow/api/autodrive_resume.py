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
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core import clock as CK
from ..infra import fsio
from ..services import waiting as WT
from ..services.ask import engine as ASK
from ..services.autodrive import act as ACT
from ..services.autodrive import resume as RS
from ..services.lanes import owner as OW
from ..services.lanes import registry as REG
from . import dispatch_launch as DLAUNCH
from . import resume_lanes as RL
from . import spawn_run as SPAWN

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
        if rec is None or self.here is None or not rec.controller:
            return rec is None or self.here is not None  # no controller on record: the repo's own
        return rec.controller == OW._controller(self.cfg, self.here, rec.clone, rec.harness, lane)

    def facts(self) -> tuple[Sequence[RS.Candidate], RS.World]:
        now, events = CLOCK.wall(), self.log.read_all()
        got = RL.plan_of(
            self.repo, self.log, self.cfg, self.st, events, now, self.plan,
            recovery=self.recovery, show_all=True, directives=False,
        )  # fmt: skip
        owned = OW.latest(events)
        cands = [
            RS.Candidate(r["lane"], r["item"], r["class"], int(r["epoch"]), bool(r["decided"]),
                         self._own(owned, r["lane"]))
            for r in got["rows"]
        ]  # fmt: skip
        paused = DLAUNCH._verified_pause_state(self.log)
        approvals = frozenset(self._approval_items(now))
        held = {w.item: ", ".join(w.globs) for w in WT.waiters(self.st, self.cfg, now)}
        live = sum(1 for e in REG.entries(self.repo) if REG.live(e, now))
        attempts: dict[str, list[float]] = {}
        for e in events:
            if e.kind == KIND and e.data.get("actor") == ACT.ACTOR and e.data.get("attempt"):
                attempts.setdefault(str(e.data.get("lane")), []).append(CK.epoch(e.ts))
        return cands, RS.World(
            now, live, paused is not False, frozenset(), approvals, held,
            {k: tuple(v) for k, v in attempts.items()},
        )  # fmt: skip

    def _approval_items(self, now: float) -> list[str]:
        out = []
        for row in ASK.pending(self.st, now):
            try:
                canon = json.loads(str(row.get("canon") or "{}"))
            except (TypeError, ValueError):
                canon = {}
            item = str(canon.get("item") or "") if isinstance(canon, dict) else ""
            out.append(item or str(row.get("subject") or ""))
        return out

    @contextlib.contextmanager
    def exclusive(self) -> Iterator[bool]:
        try:
            with fsio.file_lock(self.repo / DLAUNCH.LOCK, self.cfg.dispatch.launch_lock_wait_s):
                yield True
        except fsio.LockTimeout:
            yield False

    def live(self) -> int:
        now = CLOCK.wall()
        return sum(1 for e in REG.entries(self.repo) if REG.live(e, now))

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
        self.log.append(KIND, self.session, {**row, "class": "autodrive", "session": ""})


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
