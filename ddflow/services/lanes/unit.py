"""RS-lane-unit: the systemd user scope a detached job runs in, and its park record.

A `setsid` job leaves its session and process group, not its CGROUP: it stays inside the unit
that started it (`claude-rc@<project>.service`, KillMode=control-group), so a stop of that unit,
and of the user manager, kills it. A transient SCOPE of its own (`systemd-run --user --scope
--unit ddflow-job-<owner>-<item>-<token>`) is a cgroup the hosting unit does not own: a restart of
the hosting unit leaves it running. ci suites already run this way (`services/ci/suite_scope.py`:
the same probe, the same `--user --scope` shape); a scope, not a service, because `systemd-run
--scope` EXECS the command, so the pid the launcher reports stays the job's pid and every
liveness check in `services/jobs.py` keeps working.

What this does NOT survive, said plainly (docs/guide/workflow.md has the table): a reboot, and
`systemctl stop user@<uid>` or `loginctl terminate-user` (a user-manager stop kills every scope).
Only a system service with `User=` outlives those, and installing one is the operator's call.

The park record: a stop (SIGTERM from `systemctl stop`, or a user-manager shutdown) reaches the
job's wrapper shell, which appends `ddflow-job-parked: <time> by SIGTERM; resume: <command>` to the
job log before it ends, so a job nobody watched says it was STOPPED, not lost, and how to continue.
SIGKILL and a power cut write nothing; `jobs.status` then says "killed", as before.

Where systemd cannot run a scope (no `systemd-run`, no user bus) `auto` falls back to the plain
setsid launch and the job log says so; `required` refuses instead (never runs uncontained);
`off` is the setsid launch alone. Pure decisions here; `services/jobs.py` does the launching.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ...config_sections.lanes import JOB_UNIT_MODES
from ..ci import suite_scope as _scope
from ..ci.suite_scope import NO_EXPAND, SYSTEMD_RUN, systemd_available

#: Every job scope's name starts so; `systemctl --user list-units 'ddflow-job-*'` finds them.
PREFIX = "ddflow-job-"
#: The cleaner, the token, the loaded-name probe and the bounds are the ci suite scope's own
#: (`services/ci/suite_scope.py`): one implementation, so a ci stage and a lane job name a unit
#: the same safe way (Bc0133ca85e).
_TRIES = _scope.TRIES
_token = _scope.token
_clean = _scope.clean
_loaded = _scope.loaded
#: The resume text a park record carries is cut here (a hint to run, not a document; the log's
#: park line must stay small).
RESUME_MAX = 300


def unit_name(owner: str, item: str, token: str | None = None) -> str:
    """`ddflow-job-<owner>-<item>-<token>`: systemd-safe, bounded, unique per launch."""
    stem = "-".join(p for p in (_clean(owner), _clean(item)) if p)[: _scope.STEM_MAX].rstrip("-.")
    return f"{PREFIX}{stem + '-' if stem else ''}{token or _token()}"


@dataclass(frozen=True)
class UnitPlan:
    """How one detached job is launched: the scope's unit and argv prefix ("" / [] = the plain
    setsid launch), why it fell back, a refusal in `required` mode, and the park record's text."""

    mode: str
    unit: str = ""
    refusal: str = ""
    fallback: str = ""
    park: bool = True
    resume: str = ""
    argv: list[str] = field(default_factory=list)

    def evidence(self) -> dict[str, str]:
        """The record for a job's outcome: the mode asked for and the cgroup that holds it."""
        return {"mode": self.mode, "unit": self.unit or "setsid"}


def plan(cfg, *, owner: str, item: str, resume: str = "") -> UnitPlan:
    """The one decision a launch needs: scope or setsid, under which name, park or not."""
    mode = cfg.lanes.job_unit
    if mode not in JOB_UNIT_MODES:
        mode = "auto"
    park = bool(cfg.lanes.job_park)
    resume = resume[:RESUME_MAX]
    if mode == "off":
        return UnitPlan("off", park=park, resume=resume)
    if not systemd_available():
        why = "systemd-run --user is not usable here (no systemd-run on PATH, or no user manager)"
        if mode == "required":
            return UnitPlan("required", refusal=f"job_unit=required: {why}; not falling back")
        return UnitPlan("auto", fallback=why, park=park, resume=resume)
    for _ in range(_TRIES):
        name = unit_name(owner, item)
        if not _loaded(name):
            argv = [
                SYSTEMD_RUN,
                "--user",
                "--scope",
                "--quiet",
                "--collect",
                NO_EXPAND,
                f"--unit={name}",
                f"--description=ddflow job {_clean(item)[:60]}",
                "--",
            ]
            return UnitPlan(mode, unit=name, park=park, resume=resume, argv=argv)
    why = f"no free unit name after {_TRIES} tries"
    if mode == "required":
        return UnitPlan("required", refusal=f"job_unit=required: {why}; not falling back")
    return UnitPlan("auto", fallback=why, park=park, resume=resume)
