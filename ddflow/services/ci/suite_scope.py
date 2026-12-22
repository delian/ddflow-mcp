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
``off`` is the watcher alone. The unit name is ``ddflow-ci-<owner>-<pid>-<token>``: the owner
label (a ci owner reads ``HEAD of /tmp/x (pid N)``) is cleaned to ``[A-Za-z0-9_.-]`` and cut to
``STEM_MAX`` characters by the one cleaner the lane job units share, and the token is fresh for
every name (Bc0133ca85e). Every stage of a run (hooks, selected tests, always tests) takes its
own name from ``ScopePlan.next_unit`` and a name still loaded is skipped, because a scope the
previous stage left behind would refuse the next stage's start (Bdf64d92e87). The unit name is
recorded in the gate evidence, and `doctor`
names a scope that outlived its run (``systemctl --user stop`` is the operator's call, never
done for them). The wrapper hands the run's whole line to ``sh -c`` inside ``systemd-run``, so
the scope's cap covers the hooks and the test stage alike; ``run_shell`` still leads a session
and keeps its owner watch as the outer guard (the scope is the inner, cgroup-level guard).
"""

from __future__ import annotations

import re
import secrets
from typing import Any

from ...adapters import proc as _proc
from ...adapters import scopecontrol as _sc
from ...adapters.fs import which as _which
from ...config_sections.ci import CI_SUITE_SCOPES

#: The systemd-run executable a scope goes through.
SYSTEMD_RUN = "systemd-run"
#: Keep systemd-run from expanding `${VAR}` in the command's words: the shell's own text is not
#: systemd's (bug B76bbce9703; v256 turned the expansion on by default for a scope). Needs
#: systemd >= 254; the probe below carries it, so an older manager reads as unavailable.
NO_EXPAND = "--expand-environment=no"
#: The RuntimeMax property name: a wall-clock cap the whole scope must obey.
RUNTIME_MAX = "RuntimeMaxSec"
#: Every ci suite scope's name starts so; `systemctl --user list-units 'ddflow-ci-*'` finds them.
PREFIX = "ddflow-ci-"
#: The owner part of a unit name is cut so the whole name stays well under systemd's 255
#: characters with its `.scope` (a protocol limit, not a tunable).
STEM_MAX = 80
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
#: Distinct tokens tried before every candidate name proves taken (one random token is enough; a
#: second try covers the collision, the third is the bound). Shared with the lane job units
#: (`services/lanes/unit.py`), which use the same helpers below.
TRIES = 3


def token() -> str:
    """A fresh random suffix: every scope of every stage of every run gets its own."""
    return secrets.token_hex(3)


def clean(text: str) -> str:
    """`text` restricted to what a systemd unit name may safely carry: every run of other
    characters (a space, a slash, a parenthesis: the ci owner label is `HEAD of /tmp/x (pid N)`)
    becomes one `-`, and the ends lose `-` and `.` (Bc0133ca85e)."""
    return _SAFE.sub("-", text).strip("-.")


def loaded(name: str) -> bool:
    """Is a scope of this name already known to the user manager (running, or a failed one that
    was never collected)? `systemctl --user show` answers `LoadState=not-found` for a free name;
    a host where it cannot run says nothing, and the name is taken as free (`systemd-run` itself
    still refuses a duplicate)."""
    try:
        out = _proc.capture(
            ["systemctl", "--user", "show", "-p", "LoadState", "--value", f"{name}.scope"],
            timeout=_proc.TIMEOUTS["probe"],
        )
    except (OSError, _proc.SubprocessError):
        return False
    return out.ran and out.returncode == 0 and out.stdout.strip() not in ("", "not-found")


def systemd_available() -> bool:
    """Can a systemd USER scope RUN here, not merely resolve: `systemd-run` on PATH and a live
    user bus that `systemd-run --user` can actually speak over. A host with `systemd-run`
    installed but no user manager (a container, an SSH session whose `$XDG_RUNTIME_DIR` is
    stale) must NOT take a scope in `auto` mode: the run would name the scope then fail its
    whole suite instead of falling back (rubber_duck #1). A probe `true` proves the user
    manager can run a transient scope, which is exactly the capability the wrapper needs."""
    if _which(SYSTEMD_RUN) is None:
        return False
    probe_unit = f"ddflow-probe-{unit('ci')}"
    probe = _proc.capture(
        [
            SYSTEMD_RUN,
            "--user",
            "--scope",
            "--quiet",
            "--collect",
            NO_EXPAND,
            f"--unit={probe_unit}",
            f"--property={RUNTIME_MAX}=infinity",
            "--",
            "true",
        ],
        timeout=_proc.TIMEOUTS["probe"],
    )
    return probe.ran and probe.returncode == 0


def unit(owner: str, pid: int | None = None) -> str:
    """The transient scope unit name the run records and `systemctl` addresses:
    `ddflow-ci-<owner>-<pid>-<token>`, the owner cleaned (`clean`) and bounded, the token fresh
    on every call (Bc0133ca85e)."""
    stem = clean(owner)[:STEM_MAX].rstrip("-.")
    return (
        f"{PREFIX}{stem + '-' if stem else ''}{_proc.current_pid() if pid is None else pid}"
        f"-{token()}"
    )


def fresh_unit(owner: str, pid: int | None = None) -> str:
    """A unit name no scope of the user manager holds: a fresh token per try, a name still loaded
    skipped, at most `TRIES` tries; "" when every candidate is taken (Bdf64d92e87)."""
    for _ in range(TRIES):
        name = unit(owner, pid)
        if not loaded(name):
            return name
    return ""


class ScopePlan:
    """What one suite run does for containment: which mode and the unit name ("" = watcher).

    A run has several stages (hooks, selected tests, always tests); each takes its OWN unit name
    from `next_unit`, never the plan's single one again: a scope the previous stage left loaded
    (a failed one is kept until collected) would refuse the next stage's start and fail the whole
    run on an infrastructure message (Bdf64d92e87). ``unit`` is the name the plan reported, which
    the first stage takes."""

    def __init__(
        self,
        mode: str,
        unit_name: str = "",
        refusal: str = "",
        *,
        owner: str = "",
        pid: int | None = None,
    ) -> None:
        self.mode = mode
        self.unit = unit_name
        self.refusal = refusal
        self.owner = owner
        self.pid = pid
        self.names: list[str] = []  # every unit handed to a stage, in order
        self.stopped: list[str] = []  # the units stopped when their stage ended

    def next_unit(self) -> str:
        """The unit name for the next stage ("" = the process-group watcher for it): the plan's own
        name for the first stage, a fresh checked one (`fresh_unit`) for every later one. When
        every candidate is taken, `auto` runs that stage in the watcher; `required` still gets a
        fresh name, which systemd refuses by name: a stage is never run uncontained there."""
        if not self.unit:
            return ""
        if not self.names:
            name = self.unit
        else:
            name = fresh_unit(self.owner, self.pid)
            if not name and self.mode == "required":
                name = unit(self.owner, self.pid)
        if name:
            self.names.append(name)
        return name

    def release(self, name: str, control: _sc.ScopeControl | None = None) -> bool:
        """Stop the scope of a stage that has ended (PC-scope-teardown): whatever left the process
        group (a `setsid` child) is killed with the cgroup instead of living to RuntimeMaxSec.
        Only a name this plan handed to a stage is ever stopped, and once; returns whether the
        manager accepted the stop."""
        if not name or name not in self.names or name in self.stopped:
            return False
        done = (control or _sc.DEFAULT).stop(name)
        if done:
            self.stopped.append(name)
        return done

    def __repr__(self) -> str:  # the evidence and any debug string read this, never the fields
        return f"ScopePlan({self.mode!r}, {self.unit!r})"

    def evidence(self) -> dict[str, str]:
        """The scope's record for the gate evidence: the mode asked for and the cgroup that ran."""
        out = {"mode": self.mode, "scope": self.unit or "process-group"}
        if len(self.names) > 1:  # one unit per stage: say which cgroup ran which
            out["scopes"] = ",".join(self.names)
        if self.stopped:  # the cgroups stopped when their stage ended
            out["stopped"] = ",".join(self.stopped)
        return out


def plan(cfg: Any, *, owner: str = "ci") -> ScopePlan:
    """The one decision a run needs: which mode, the unit name ("" = watcher only) and, in
    ``required`` mode without systemd, why it is refused by the caller."""
    mode = cfg.ci.suite_scope
    if mode not in CI_SUITE_SCOPES:
        mode = "auto"
    if mode == "off":
        return ScopePlan("off", "", "")
    available = systemd_available()
    unit_name = fresh_unit(owner) if available else ""
    if available and not unit_name:  # every candidate name is taken: as without systemd
        available = False
    if mode == "required" and not available:
        return ScopePlan(
            "required",
            "",
            "suite_scope=required needs systemd-run on PATH, a user bus and a free unit name; "
            "not falling back",
        )
    if mode == "auto" and not available:
        return ScopePlan(
            "off", "", ""
        )  # the watcher, which the evidence says (never a silent guess)
    return ScopePlan(mode, unit_name, "", owner=owner)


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
