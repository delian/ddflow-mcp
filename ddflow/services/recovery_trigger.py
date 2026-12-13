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

Ports and adapters: this is a service and adds no port. It reuses `adapters.clock` for time,
`infra.fsio` for the flocks and the stamp, and the services `jobs` (the detached launcher,
which owns the process, and the job probes), `gates.running`, `mergequeue` and `recovery`.
It reads no environment and runs no git.
"""

from __future__ import annotations

import json
import math
import shlex
import sys
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.clock import Clock
from ..config import Config
from ..core import recovery_plan as RP
from ..core import schedule_fire as SF
from ..core.measuring import is_measuring
from ..core.model import State, fold
from ..core.plain import plain
from ..infra import fsio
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
#: Held only to test the interval and write ``STAMP``: two starts cannot both find it due.
CLAIM = "recovery-trigger.claim.lock"
#: The last pass: its one JSON line, and whatever the detached process wrote to its stderr.
LOG = "recovery-trigger.log"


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
    """The SAFE_AUTO actions of ``EFFECTS``, triaged without a lease sweep. A running queue
    entry is left out while an integrator holds it: that one is being worked on."""
    facts = RP.Facts(
        dead=tuple(plain(m) for m in RUN.dead_runs(repo)),
        jobs=tuple(SR.job_rows(st, JOBS)),
        queue=()
        if MQ.holder(repo)
        else tuple(e.item for e in MQ.entries(repo) if e.state == MQ.RUNNING),
    )
    limits = RP.Limits(max_attempts=cfg.recover.max_attempts)
    actions = RP.triage(facts, (clock or CLOCK).wall(), limits, allow_abandon=False)
    # One action per effect, item and gate: a gate killed twice records one outcome.
    mine = {
        (a.evidence["effect"], a.item, a.evidence.get("gate"), a.evidence.get("job")): a
        for a in SR.constrain_actions(actions, cfg, repo)
        if a.cls == RP.SAFE_AUTO and a.evidence.get("effect") in EFFECTS
    }
    return list(mine.values())


def trigger_lock(repo: Path):
    """The automatic pass's own flock (`SR.pass_lock`)."""
    return SR.pass_lock(repo, LOCK)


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
        last = float((SR.local_dir(repo) / STAMP).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return True  # no stamp, or a torn one
    return not math.isfinite(last) or now - last >= cfg.recover.trigger_interval_s


def spawn(repo: Path, agent: str) -> bool:
    """Start the pass detached through the job launcher, running THIS code, its output in
    ``LOG`` (the last pass). Returns at once."""
    root = shlex.quote(str(Path(__file__).resolve().parents[2]))
    # -P: without it `-c` puts the working directory, a checkout with a `ddflow/` of its own,
    # ahead of PYTHONPATH.
    code = "import sys; from ddflow.services.recovery_trigger import main; sys.exit(main())"
    command = (
        f'PYTHONPATH={root}"${{PYTHONPATH:+:$PYTHONPATH}}" '
        f"{shlex.join([sys.executable, '-P', '-c', code, str(repo), agent])}"
    )
    JOBS.launch(command, Path(repo), SR.local_dir(repo) / LOG)
    return True


def start(
    repo: Path,
    *,
    st: State,
    cfg: Config,
    agent: str = "",
    dry_run: bool = False,
    clock: Clock | None = None,
) -> bool:
    """Start a detached pass if something is owed and one is due. True when it was started.
    ``st`` is the caller's fold: nothing is read from the event log here. Never raises and
    never waits for the pass: a session start must not fail or slow on housekeeping."""
    try:
        if dry_run or is_measuring() or not (Path(repo) / ".ddflow").is_dir():
            return False
        if off_reason(repo, cfg):
            return False
        now = (clock or CLOCK).wall()
        if not _due(repo, cfg, now) or not pending(repo, st):
            return False
        with SR.pass_lock(repo, CLAIM) as held:
            if not held or not _due(repo, cfg, now):
                return False
            # The ATTEMPT is stamped: a spawn that fails is not retried on every call.
            fsio.replace_text(SR.local_dir(repo) / STAMP, f"{now}\n", fsync=False)
        return spawn(repo, agent)
    except SF.NONFATAL as exc:  # reported, never raised into the caller
        SF.raise_if_fatal(exc)
        sys.stderr.write(f"ddflow: automatic recovery not started ({exc})\n")
        return False


def main(argv: list[str] | None = None) -> int:
    """The detached process: ``<repo> <agent>``; one JSON line on stdout, flushed at once."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != len(("repo", "agent")):
        sys.stderr.write("usage: <repo> <agent>\n")
        return 2
    report = run_pass(Path(args[0]), agent=args[1])
    sys.stdout.write(json.dumps({"at": CLOCK.wall(), **report}) + "\n")
    sys.stdout.flush()
    return 0
