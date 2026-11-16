"""The ci / unit_tests suite's containment scope (DX-ci-suite-cgroup-scope): each suite runs
in a transient systemd USER scope -- a cgroup -- with a hard wall-clock cap, falling back to the
process-group watcher where ``systemd-run`` is not usable.

A process-group kill misses children that left the group (``setsid``, a pytest forkserver
worker); the owner watchdog covers the group, but no wall-clock cap is enforced on a suite whose
owner vanished without killing it. A systemd scope fixes both:

* ``RuntimeMaxSec`` -- a timer the user manager enforces on the WHOLE cgroup, so a suite cannot
  outlive the run's budget by one process (once the owner is gone there is no process group left
  to signal, but the timer still fires);
* ``KillMode=control-group`` with ``systemctl --user stop <unit>.scope`` -- a stop kills the
  cgroup's every member, whatever process group they moved to.

The knob `[ci].suite_scope` picks: ``auto`` takes systemd where it works and the watcher
otherwise; ``required`` runs ONLY in a scope and reports unavailable where systemd cannot;
``off`` is the watcher alone. The unit name is recorded in the gate evidence, and `doctor`
names a scope that outlived its run (``systemctl --user stop`` is the operator's call, never
done for them). The wrapper hands the run's whole line to ``sh -c`` inside ``systemd-run``, so
the scope's cap covers the hooks and the test stage alike; ``run_shell`` still leads a session
and keeps its owner watch as the outer guard (the scope is the inner, cgroup-level guard).
"""

from __future__ import annotations

import os
import secrets
import shlex
import shutil
from typing import Any

from ...adapters import proc as _proc
from ...config_sections.ci import CI_SUITE_SCOPES

#: The systemd-run executable a scope goes through.
SYSTEMD_RUN = "systemd-run"
#: The RuntimeMax property name: a wall-clock cap the whole scope must obey.
RUNTIME_MAX = "RuntimeMaxSec"


def resolve_and_wrap(command: str, timeout_s: float | None, unit_name: str = "") -> str:
    """``command`` as a shell line through `systemd-run --user --scope` carrying the hard cap --
    UNLESS ``unit_name`` is empty (the caller resolved no scope; do not call a second probe here,
    ``require`` mode's never-fall-back is the caller's). The caller probes availability ONCE,
    in `plan`, and this only shapes the words the same `_shell_group` rebuilds; the libc behind
    `subprocess` is asserted by the tests."""
    if not unit_name:
        return command
    return " ".join(
        shlex.quote(w)
        for w in (
            SYSTEMD_RUN,
            "--user",
            "--scope",
            "--quiet",
            f"--unit={unit_name or unit('ci')}",
            f"--property={RUNTIME_MAX}={'infinity' if timeout_s is None else max(1, int(timeout_s))}",
            "--property=KillMode=control-group",
            "--",
            "sh",
            "-c",
            command,
        )
    )


def systemd_available() -> bool:
    """Can a systemd USER scope RUN here, not merely resolve: `systemd-run` on PATH and a live
    user bus that `systemd-run --user` can actually speak over. A host with `systemd-run`
    installed but no user manager (a container, an SSH session whose `$XDG_RUNTIME_DIR` is
    stale) must NOT take a scope in `auto` mode: the run would name the scope then fail its
    whole suite instead of falling back (rubber_duck #1). A probe `true` proves the user
    manager can run a transient scope, which is exactly the capability the wrapper needs."""
    if shutil.which(SYSTEMD_RUN) is None:
        return False
    probe_unit = f"ddflow-probe-{unit('ci')}"
    probe = _proc.capture(
        [
            SYSTEMD_RUN,
            "--user",
            "--scope",
            "--quiet",
            f"--unit={probe_unit}",
            f"--property={RUNTIME_MAX}=infinity",
            "--",
            "true",
        ],
        timeout=_proc.TIMEOUTS["probe"],
    )
    return probe.ran and probe.returncode == 0


def resolve(cfg: Any, *, owner: str = "ci") -> str:
    """The scope unit for this run, or "" (the watcher only), from `[ci].suite_scope`.

    ``auto`` returns "" where systemd is not available; ``off`` always ""; ``required`` also
    returns "" here -- the REFUSAL is the caller's to surface (the caller knows whether this run
    is a suite the scope must contain). Callers ask `plan` instead; this is the narrow read."""
    return plan(cfg, owner=owner).unit


def unit(owner: str, pid: int | None = None) -> str:
    """The transient scope unit name the run records and `systemctl` addresses."""
    return f"ddflow-ci-{owner}-{os.getpid() if pid is None else pid}-{secrets.token_hex(3)}"


class ScopePlan:
    """What one suite run does for containment: which mode and the unit name ("" = watcher)."""

    def __init__(self, mode: str, unit_name: str = "", refusal: str = "") -> None:
        self.mode = mode
        self.unit = unit_name
        self.refusal = refusal

    def __repr__(self) -> str:  # the evidence and any debug string read this, never the fields
        return f"ScopePlan({self.mode!r}, {self.unit!r})"

    def evidence(self) -> dict[str, str]:
        """The scope's record for the gate evidence: the mode asked for and the cgroup that ran."""
        return {"mode": self.mode, "scope": self.unit or "process-group"}


def plan(cfg: Any, *, owner: str = "ci") -> ScopePlan:
    """The one decision a run needs: which mode, the unit name ("" = watcher only) and, in
    ``required`` mode without systemd, why it is refused by the caller."""
    mode = cfg.ci.suite_scope
    if mode not in CI_SUITE_SCOPES:
        mode = "auto"
    if mode == "off":
        return ScopePlan("off", "", "")
    available = systemd_available()
    unit_name = unit(owner) if available else ""
    if mode == "required" and not available:
        return ScopePlan(
            "required",
            "",
            "suite_scope=required needs systemd-run on PATH and a user bus; not falling back",
        )
    if mode == "auto" and not available:
        return ScopePlan(
            "off", "", ""
        )  # the watcher, which the evidence says (never a silent guess)
    return ScopePlan(mode, unit_name, "")


def scope_notes() -> list[str]:
    """`doctor` NOTEs: this host's live ddflow ci suite scopes, named, never stopped. A scope
    (a cgroup) the user manager still runs although its suite is gone, or that outlived the run
    that owns it, is the caller's to `systemctl --user stop` once checked. The read is
    best-effort: no systemctl / no user bus names nothing."""
    try:
        out = _proc.run(
            ["systemctl", "--user", "list-units", "--type=scope", "--all", "--no-legend"],
            capture_output=True,
            text=True,
            timeout=_proc.TIMEOUTS["probe"],
        )
    except (OSError, _proc.SubprocessError):
        return []
    notes = []
    for line in out.stdout.splitlines():
        if not line.strip():
            continue
        try:
            name = line.split()[0]
        except IndexError:
            continue
        if name.startswith("ddflow-ci-") and name.endswith(".scope"):
            notes.append(
                f"ddflow ci suite scope: {name} is still loaded in the user manager; end it "
                f"with `systemctl --user stop {name}` once checked (it is the cgroup that ran a "
                "suite, so its RuntimeMax has passed or its run is gone)"
            )
    return notes
