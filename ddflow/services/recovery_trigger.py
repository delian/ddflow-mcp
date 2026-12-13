"""Start the safe recovery pass by itself from a session start and `brief`
(AR-safe-pass-trigger; research R-auto-recover-2026-12-13, decision D-auto-recovery-policy).

The pass applies three effects of the recovery plan and no other -- ``job_end``,
``record_unavailable`` and ``requeue`` -- which only write down what a dead process left
unsaid. It never measures or changes a lease, a tree or a branch.

Two halves. ``start`` runs in the caller: a cheap look at whether anything is owed (no git,
no replay beyond the State the caller already holds), a throttle, then a detached process.
The caller never waits for it. ``run_pass`` runs in that process: one pass at a time (a
non-blocking flock of its own), at most ``[recover].trigger_max_actions`` applied actions and
``trigger_budget_s`` seconds, each action through `services.recovery.apply`, so the kill
switch, `[recover].auto`, the circuit breaker and the recovery flock hold here too.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import sys
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.clock import Clock
from ..config import Config
from ..core import recovery_plan as RP
from ..core.measuring import is_measuring
from ..core.model import State, fold
from ..core.plain import plain
from ..infra import fsio
from ..infra import proc as PROC
from . import identity as ID
from . import jobs as JOBS
from . import mergequeue as MQ
from . import recovery as SR
from .gates import running as RUN

#: The effects this pass may apply. Each records something a dead process left unrecorded.
EFFECTS = ("job_end", "record_unavailable", "requeue")

#: One automatic pass at a time: held over measuring AND applying, so a second start cannot
#: act on what the first has already settled. `SR.apply` takes the recovery flock inside it.
LOCK = "recovery.trigger.lock"
STAMP = "recovery-trigger.last"
#: One JSON line per pass, and whatever the detached process wrote to its stderr.
LOG = "recovery-trigger.log"
_LOG_MAX_BYTES = 1 << 20  # cap: started afresh once past a megabyte, never grows without end


def off_reason(repo: Path, cfg: Config) -> str:
    """Why the configuration keeps the automatic pass from doing anything, "" when it may."""
    rc = cfg.recover
    if not rc.enabled:
        return "recover.enabled=false"
    if rc.auto != "safe":
        return f'recover.auto="{rc.auto}"'
    if rc.trigger_max_actions <= 0:
        return "recover.trigger_max_actions=0"
    if SR.kill_switch_path(repo).exists():
        return "recovery.stop present in .ddflow/local"
    return ""


def pending(repo: Path, st: State) -> bool:
    """Is anything owed: a finished job not recorded as ended, a gate run whose process died,
    or a queue entry left running with no integrator. Reads processes and marker files only."""
    if any(not j.ended_at and JOBS.status(j).state in ("exited", "gone") for j in st.jobs.values()):
        return True
    if RUN.dead_runs(repo):
        return True
    return any(e.state == MQ.RUNNING for e in MQ.entries(repo)) and MQ.holder(repo) is None


def plan(repo: Path, cfg: Config, st: State, *, clock: Clock | None = None) -> list[RP.Action]:
    """The SAFE_AUTO actions of ``EFFECTS``, triaged without a lease sweep."""
    facts = RP.Facts(
        dead=tuple(plain(m) for m in RUN.dead_runs(repo)),
        jobs=tuple(SR.job_rows(st, JOBS)),
        queue=tuple(e.item for e in MQ.entries(repo) if e.state == MQ.RUNNING),
    )
    limits = RP.Limits(max_attempts=cfg.recover.max_attempts)
    actions = RP.triage(facts, (clock or CLOCK).wall(), limits, allow_abandon=False)
    return [
        a
        for a in SR.constrain_actions(actions, cfg, repo)
        if a.cls == RP.SAFE_AUTO and a.evidence.get("effect") in EFFECTS
    ]


@contextlib.contextmanager
def trigger_lock(repo: Path):
    """Hold the automatic pass's flock, or yield False because another pass holds it."""
    d = SR.local_dir(repo)
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(fsio.file_lock(d / LOCK, 0))
        except fsio.LockTimeout:
            yield False
            return
        yield True


def run_pass(
    repo: Path, *, agent: str = "", dry_run: bool = False, clock: Clock | None = None
) -> dict[str, Any]:
    """One bounded pass. ``planned`` names every candidate as ``effect:item``, ``applied`` holds
    the rows of the ones attempted, ``left`` counts those not applied, ``stopped`` says why the
    pass did less than it could. ``dry_run`` appends nothing."""
    clock = clock or CLOCK
    cfg = Config.load(repo)
    report: dict[str, Any] = {"planned": [], "applied": [], "left": 0, "stopped": ""}
    with trigger_lock(repo) as held:
        if not held:
            report["stopped"] = "another automatic recovery pass is running"
            return report
        log, _who = ID.open_log(repo, cfg, agent)
        reason = off_reason(repo, cfg) or SR.stop_reason(repo, cfg, log, clock=clock)
        if reason:
            report["stopped"] = reason
            return report
        actions = plan(repo, cfg, fold(log.read_all(), strict=False), clock=clock)
        report["planned"] = [f"{a.evidence['effect']}:{a.item}" for a in actions]
        report["left"] = len(actions)
        if dry_run:
            return report
        deadline = clock.monotonic() + cfg.recover.trigger_budget_s
        done = 0
        for action in actions:
            if done >= cfg.recover.trigger_max_actions:
                report["stopped"] = "action cap reached (recover.trigger_max_actions)"
                break
            if clock.monotonic() >= deadline:
                report["stopped"] = "time budget spent (recover.trigger_budget_s)"
                break
            status: dict[str, Any] = {}
            row = SR.apply(repo, log, log.agent_id, [action], cfg=cfg, status=status, clock=clock)[
                0
            ]
            report["applied"].append(row)
            done += bool(row["applied"])  # a step that did nothing does not use up the cap
            if status["paused"]:
                report["stopped"] = status["stop_reason"]
                break
        report["left"] = len(actions) - done
    return report


def _due(repo: Path, cfg: Config, now: float) -> bool:
    try:
        last = float((SR.local_dir(repo) / STAMP).read_text().strip())
    except (OSError, ValueError):
        return True  # no stamp, or a torn one
    return not math.isfinite(last) or now - last >= cfg.recover.trigger_interval_s


def spawn(repo: Path, agent: str) -> bool:
    """Start the pass in a process and session of its own, running THIS code, output to
    ``LOG``. Returns at once."""
    local = SR.local_dir(repo)
    local.mkdir(parents=True, exist_ok=True)
    out = local / LOG
    root = str(Path(__file__).resolve().parents[2])
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH", "")])),
    }
    mode = "w" if out.exists() and out.stat().st_size > _LOG_MAX_BYTES else "a"
    with open(out, mode, encoding="utf-8") as fh:  # the child holds its own copy
        # -P: without it `-c` puts the working directory, a checkout with a `ddflow/` of its
        # own, ahead of PYTHONPATH.
        PROC.popen(
            [
                sys.executable,
                "-P",
                "-c",
                "from ddflow.services.recovery_trigger import main; main()",
                str(repo),
                agent,
            ],
            stdout=fh,
            stderr=fh,
            env=env,
            cwd=str(repo),
            start_new_session=True,
        )
    return True


def start(
    repo: Path,
    *,
    agent: str = "",
    cfg: Config | None = None,
    st: State | None = None,
    dry_run: bool = False,
    clock: Clock | None = None,
) -> bool:
    """Start a detached pass if something is owed and one is due. True when it was started.
    Never raises and never waits: a session start must not fail or slow on housekeeping."""
    try:
        if dry_run or is_measuring() or not (Path(repo) / ".ddflow").is_dir():
            return False
        cfg = cfg or Config.load(repo)
        if off_reason(repo, cfg):
            return False
        now = (clock or CLOCK).wall()
        if not _due(repo, cfg, now):
            return False
        if st is None:
            log, _who = ID.open_log(repo, cfg, agent)
            st = fold(log.read_all(), strict=False)
        if not pending(repo, st):
            return False
        # The ATTEMPT is stamped: a spawn that fails is not retried on every call.
        stamp = SR.local_dir(repo) / STAMP
        stamp.parent.mkdir(parents=True, exist_ok=True)
        fsio.replace_text(stamp, f"{now}\n", fsync=False)
        return spawn(repo, agent)
    except Exception as exc:  # reported, never raised into the caller
        print(f"ddflow: automatic recovery not started ({exc})", file=sys.stderr)
        return False


def main(argv: list[str] | None = None) -> None:
    """The detached process: ``<repo> <agent>``; one JSON line per pass on stdout."""
    repo, agent = (argv or sys.argv[1:])[:2]
    report = run_pass(Path(repo), agent=agent)
    print(json.dumps({"at": CLOCK.wall(), **report}), flush=True)
