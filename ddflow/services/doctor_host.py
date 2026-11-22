"""RS-host-selfheal: `ddflow doctor` reads the HOSTING arrangement and says what would not survive.

Three kills on 2026-11-21 (a reboot, a stop of the user manager, a restart of the unit that hosts
the agents) each ended every lane, and the unit that hosts them had an unbounded crash loop (501
restarts recorded) that its own start limit could never trip. Nothing said so beforehand. These
checks READ the host and NAME each gap; ddflow never edits a unit file, enables linger, installs a
drop-in or reboots anything: the operator or the host administrator applies host changes.

Class: a LANE HOST is a host whose user manager runs at least one unit named by
`[health].host_units` (default `claude-rc@*.service`). Linger, the user manager and the unit's
restart policy are checked there only; a reboot waiting to happen and a boot id that changed since
ddflow last looked are checked wherever systemd is. Where systemd is absent (no `systemctl`, no
`/run/systemd/system`: a container, macOS, WSL1) every check is skipped silently.

Each finding carries a dedupe key, an owner and the next call, so an alert is never a bare
sentence (rule r-alert-owner-next-call). Facts are gathered by `collect` (systemctl and loginctl
through the process port, files under an injectable root), judged by the pure `findings`.
"""

from __future__ import annotations

import fnmatch
import getpass
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters import proc as _proc
from ..adapters.fs import which as _which
from ..infra.worktree import _boot

#: The properties read from each unit, in one `systemctl show`.
_PROPS = ("Restart", "RestartUSec", "StartLimitIntervalUSec", "StartLimitBurst", "KillMode")
#: systemd.time units, long and short spellings, seconds each (`10s`, `10sec`, `1min`, `2hr`, `3days`).
_SPAN_UNITS = {
    **dict.fromkeys(("us", "usec"), 1e-6),
    **dict.fromkeys(("ms", "msec"), 1e-3),
    **dict.fromkeys(("s", "sec", "second", "seconds"), 1.0),
    **dict.fromkeys(("m", "min", "minute", "minutes"), 60.0),
    **dict.fromkeys(("h", "hr", "hour", "hours"), 3600.0),
    **dict.fromkeys(("d", "day", "days"), 86400.0),
    **dict.fromkeys(("w", "week", "weeks"), 604800.0),
}
_SPAN_PART = re.compile(
    r"(\d+(?:\.\d+)?)\s*(" + "|".join(sorted(_SPAN_UNITS, key=len, reverse=True)) + r")\b"
)
#: Restart policies that bring a unit back after a crash.
_RESTARTING = frozenset({"always", "on-failure", "on-abnormal", "on-abort", "on-watchdog"})
#: Names shown per finding (bounded: a host with many units stays one readable line each).
_SHOWN = 5


def parse_span(text: str) -> float | None:
    """A systemd time span (`10s`, `1min 30s`, `infinity`, `0`) in seconds; None when unreadable.
    `infinity` is `inf`; a bare number is microseconds, as `systemctl show` prints `...USec` raw."""
    t = (text or "").strip()
    if not t:
        return None
    if t == "infinity":
        return float("inf")
    if t.isdigit():
        return int(t) / 1e6
    parts = _SPAN_PART.findall(t)
    if not parts or _SPAN_PART.sub("", t).strip():
        return None
    total = 0.0
    for num, unit in parts:
        total += float(num) * _SPAN_UNITS[unit]
    return total


@dataclass(frozen=True)
class UnitFacts:
    name: str
    restart: str = ""
    restart_s: float | None = None
    start_limit_interval_s: float | None = None
    start_limit_burst: int | None = None
    kill_mode: str = ""


@dataclass
class HostFacts:
    """What the host said. `None` / "" is "could not read", never "fine"."""

    systemd: bool = False
    user: str = ""
    linger: bool | None = None
    manager: str = ""  # `systemctl --user is-system-running`: running, degraded, ... or ""
    units: list[UnitFacts] = field(default_factory=list)
    reboot_required: bool = False
    reboot_packages: list[str] = field(default_factory=list)
    boot_now: str = ""
    boot_before: str = ""


@dataclass(frozen=True)
class Finding:
    key: str  # the dedupe key: one alert per key
    owner: str  # who acts: operator (the host administrator) or the agent
    text: str
    next_call: str

    def render(self) -> str:
        return f"host: {self.text} Owner: {self.owner}. Next: {self.next_call} [dedupe: {self.key}]"


def systemd_present(root: Path = Path("/")) -> bool:
    """`systemctl` on PATH and systemd running as init (`/run/systemd/system` exists)."""
    return _which("systemctl") is not None and (root / "run/systemd/system").is_dir()


def _systemctl(*args: str) -> str | None:
    r = _proc.capture(["systemctl", "--user", *args], timeout=_proc.TIMEOUTS["probe"])
    return r.stdout if r.ran and r.returncode == 0 else None


def _linger(user: str, uid: int, root: Path) -> bool | None:
    if _which("loginctl") is not None:
        r = _proc.capture(
            ["loginctl", "show-user", str(uid), "-p", "Linger", "--value"],
            timeout=_proc.TIMEOUTS["probe"],
        )
        if r.ran and r.returncode == 0 and r.stdout.strip() in ("yes", "no"):
            return r.stdout.strip() == "yes"
    if user:  # logind keeps one file per lingering user: absent means Linger=no
        return (root / "var/lib/systemd/linger" / user).exists()
    return None


def _unit_names(patterns: list[str]) -> list[str]:
    out = _systemctl("list-units", "--type=service", "--all", "--plain", "--no-legend")
    if out is None:
        return []
    names = [ln.split()[0] for ln in out.splitlines() if ln.strip()]
    return sorted({n for n in names if any(fnmatch.fnmatch(n, p) for p in patterns)})


def _unit(name: str) -> UnitFacts:
    out = _systemctl("show", name, *[f"-p{p}" for p in _PROPS]) or ""
    got = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    burst = got.get("StartLimitBurst", "")
    return UnitFacts(
        name=name,
        restart=got.get("Restart", ""),
        restart_s=parse_span(got.get("RestartUSec", "")),
        start_limit_interval_s=parse_span(got.get("StartLimitIntervalUSec", "")),
        start_limit_burst=int(burst) if burst.isdigit() else None,
        kill_mode=got.get("KillMode", ""),
    )


def collect(repo: Path, patterns: list[str], root: Path = Path("/")) -> HostFacts:
    """Read the host. Read-only: `systemctl --user show/list-units`, `loginctl show-user`, files
    under ``root`` and the repository's own boot marker (it is NOT updated: `observe_boot` is the
    MCP server's, and a doctor run must not erase the evidence it reports)."""
    facts = HostFacts(systemd=systemd_present(root))
    if not facts.systemd:
        return facts
    try:
        facts.user = getpass.getuser()
    except (KeyError, OSError):
        facts.user = ""
    facts.reboot_required = (root / "var/run/reboot-required").exists()
    pkgs = root / "var/run/reboot-required.pkgs"
    if pkgs.exists():
        try:
            facts.reboot_packages = sorted(
                {p.strip() for p in pkgs.read_text(encoding="utf-8").splitlines() if p.strip()}
            )
        except (OSError, UnicodeError):
            pass
    facts.boot_now = _boot.boot_id()
    facts.boot_before = _boot.stored_boot(repo)
    names = _unit_names(patterns)
    if names:  # a lane host: the user-manager questions matter only where units live in it
        facts.units = [_unit(n) for n in names]
        facts.linger = _linger(facts.user, os.getuid(), root)
        state = _systemctl("is-system-running")
        facts.manager = (state or "").strip()
    return facts


def _names(units: list[UnitFacts]) -> str:
    shown = ", ".join(u.name for u in units[:_SHOWN])
    return shown + (f" (+{len(units) - _SHOWN} more)" if len(units) > _SHOWN else "")


def findings(facts: HostFacts) -> list[Finding]:
    """Judge the facts. Pure: the same facts give the same findings, in a fixed order."""
    if not facts.systemd:
        return []
    out: list[Finding] = []
    if facts.units:
        if facts.linger is False:
            out.append(
                Finding(
                    "host-linger-off",
                    "operator (host administrator)",
                    f"user {facts.user or '?'} has Linger=no, so the user manager (and every lane unit "
                    f"in it: {_names(facts.units)}) stops at the last logout and does not start at boot.",
                    f"sudo loginctl enable-linger {facts.user or '<user>'}",
                )
            )
        if facts.manager and facts.manager not in ("running", "starting"):
            out.append(
                Finding(
                    "host-user-manager-" + facts.manager,
                    "operator (host administrator)",
                    f"the systemd user manager reports {facts.manager!r}, not running: "
                    "units hosted in it may be failed or stuck.",
                    "systemctl --user --failed",
                )
            )
        out.extend(_unit_findings(facts.units))
    if facts.reboot_required:
        pk = f" ({', '.join(facts.reboot_packages[:_SHOWN])})" if facts.reboot_packages else ""
        out.append(
            Finding(
                "host-reboot-required",
                "operator (host administrator)",
                f"a reboot is pending{pk}; a reboot ends every lane and detached job on this host.",
                "run `ddflow handoff` and wait for running jobs, then reboot at a time that suits "
                "(docs/guide/operations-restart.md)",
            )
        )
    if facts.boot_now and facts.boot_before and facts.boot_now != facts.boot_before:
        out.append(
            Finding(
                "host-boot-id-changed",
                "agent",
                "the boot id changed since ddflow last looked "
                f"({facts.boot_before[:8]} -> {facts.boot_now[:8]}): the host rebooted, so every "
                "recorded pid is dead and leases held by lanes of the old boot are orphaned.",
                "`ddflow recover` lists the work to resume, then `ddflow handoff`",
            )
        )
    return out


def _unit_findings(units: list[UnitFacts]) -> list[Finding]:
    out: list[Finding] = []
    no_restart = [u for u in units if u.restart and u.restart not in _RESTARTING]
    if no_restart:
        out.append(
            Finding(
                "host-unit-no-restart",
                "operator (host administrator)",
                f"Restart= is not set to restart after a crash on {_names(no_restart)}.",
                "set Restart=always (or on-failure) in a user drop-in, `systemctl --user daemon-reload`",
            )
        )
    unbounded = [
        u
        for u in units
        if u.restart in _RESTARTING
        and u.restart_s is not None
        and u.start_limit_interval_s is not None
        and u.start_limit_burst is not None
        and u.start_limit_interval_s != 0
        and u.start_limit_burst * max(u.restart_s, 0.0) >= u.start_limit_interval_s
    ]
    if unbounded:
        u0 = unbounded[0]
        out.append(
            Finding(
                "host-unit-start-limit-never-trips",
                "operator (host administrator)",
                f"{_names(unbounded)}: RestartSec={u0.restart_s:g}s with StartLimitBurst="
                f"{u0.start_limit_burst} per {u0.start_limit_interval_s:g}s can never trip the start "
                "limit, so a unit that fails at once restarts for ever (501 restarts were recorded "
                "on 2026-08-24).",
                "add StartLimitIntervalSec=10min and StartLimitBurst=5 to a user drop-in, "
                "`systemctl --user daemon-reload`",
            )
        )
    loose = [u for u in units if u.kill_mode in ("process", "none")]
    if loose:
        out.append(
            Finding(
                "host-unit-kill-mode",
                "operator (host administrator)",
                f"KillMode={loose[0].kill_mode} on {_names(loose)}: a stop leaves the unit's child "
                "processes running outside its control (orphans), and a restart starts a second set.",
                "KillMode=control-group (the default) unless a drop-in chose otherwise on purpose",
            )
        )
    return out


def doctor_notes(repo: Path, cfg, root: Path = Path("/")) -> list[str]:
    """The notes `ddflow doctor` shows: empty when `[health].host_checks` is off, when systemd is
    absent, or when the host is in order. Read-only."""
    if not cfg.health.host_checks:
        return []
    facts = collect(repo, list(cfg.health.host_units), root)
    return [f.render() for f in findings(facts)]
