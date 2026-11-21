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

import re
import secrets
from dataclasses import dataclass, field

from ...adapters import proc as _proc
from ...config_sections.lanes import JOB_UNIT_MODES
from ..ci.suite_scope import SYSTEMD_RUN, systemd_available

#: Every job scope's name starts so; `systemctl --user list-units 'ddflow-job-*'` finds them.
PREFIX = "ddflow-job-"
#: A unit name is at most 255 characters with its `.scope`; the owner and item part is cut so the
#: whole name stays well under that (a protocol limit, not a tunable).
_STEM_MAX = 80
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
#: Distinct tokens tried before every candidate name proves taken (one random token is enough; a
#: second try covers the collision, the third is the bound).
_TRIES = 3
#: The resume text a park record carries is cut here (a hint to run, not a document; the log's
#: park line must stay small).
RESUME_MAX = 300


def _token() -> str:
    return secrets.token_hex(3)


def _clean(text: str) -> str:
    return _SAFE.sub("-", text).strip("-.")


def unit_name(owner: str, item: str, token: str | None = None) -> str:
    """`ddflow-job-<owner>-<item>-<token>`: systemd-safe, bounded, unique per launch."""
    stem = "-".join(p for p in (_clean(owner), _clean(item)) if p)[:_STEM_MAX].rstrip("-.")
    return f"{PREFIX}{stem + '-' if stem else ''}{token or _token()}"


def _loaded(name: str) -> bool:
    """Is a scope of this name already known to the user manager? `systemctl --user show` answers
    `LoadState=not-found` for a free name; a host where it cannot run says nothing, and the name
    is taken as free (`systemd-run` itself still refuses a duplicate)."""
    try:
        out = _proc.capture(
            ["systemctl", "--user", "show", "-p", "LoadState", "--value", f"{name}.scope"],
            timeout=_proc.TIMEOUTS["probe"],
        )
    except (OSError, _proc.SubprocessError):
        return False
    return out.ran and out.returncode == 0 and out.stdout.strip() not in ("", "not-found")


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
                f"--unit={name}",
                f"--description=ddflow job {_clean(item)[:60]}",
                "--",
            ]
            return UnitPlan(mode, unit=name, park=park, resume=resume, argv=argv)
    why = f"no free unit name after {_TRIES} tries"
    if mode == "required":
        return UnitPlan("required", refusal=f"job_unit=required: {why}; not falling back")
    return UnitPlan("auto", fallback=why, park=park, resume=resume)
