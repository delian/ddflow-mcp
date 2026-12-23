"""The `Containment` port: which containment tiers this host can give, and the choice among them
(PC-containment-port).

A process ddflow starts has a lifetime class (`ephemeral`: dies with its owner; `durable`:
survives it; `shared-daemon`: serves many owners and is stopped on purpose) and the host offers
up to four tiers of containment, best first:

    3  a transient systemd user scope (a cgroup the manager can stop, `setsid` children included)
    2  a delegated cgroup of our own (`cgroup.kill`)
    1  a subreaper supervisor (orphans are re-parented to us and reaped)
    0  the process group plus an owner watcher

This port is the ONE place that probes the host for them (`facts()`, read-only: nothing is
started, signalled or written). `decide()` is pure: from the facts, a lifetime and the operator's
floor it names the tier, whether the run is torn down with its owner, and, when the floor cannot
be met, a refusal instead of a silent fallback. Callers (the spawn sites) act on the decision;
what each tier does when it is applied is theirs, and a lower tier is always named, never hidden.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

try:  # a CPython built without _ctypes still loads the adapter; the subreaper probe is then False
    import ctypes
except ImportError:
    ctypes = None  # type: ignore[assignment]

from . import env as _env
from . import fs as _fs
from .ports import port


class Lifetime(StrEnum):
    EPHEMERAL = "ephemeral"
    DURABLE = "durable"
    SHARED_DAEMON = "shared-daemon"


class Tier(IntEnum):
    NONE = -1  #: no containment: a durable process is left alone on purpose
    GROUP = 0
    SUBREAPER = 1
    CGROUP = 2
    SCOPE = 3


@dataclass(frozen=True)
class Facts:
    """What this host can do, as observed (never assumed)."""

    systemd_user: bool = False
    cgroup_delegated: bool = False
    subreaper: bool = False
    process_group: bool = False

    def best(self) -> Tier:
        for tier, have in (
            (Tier.SCOPE, self.systemd_user),
            (Tier.CGROUP, self.cgroup_delegated),
            (Tier.SUBREAPER, self.subreaper),
            (Tier.GROUP, self.process_group),
        ):
            if have:
                return tier
        return Tier.NONE


@dataclass(frozen=True)
class Decision:
    """The outcome for one spawn: ``tier`` to apply, whether it is ``teardown`` with its owner,
    and ``refused`` (non-empty text) when the operator's floor cannot be met: then nothing is
    spawned uncontained."""

    lifetime: str
    tier: Tier
    teardown: bool
    own_unit: bool
    refused: str = ""
    why: str = ""


def decide(facts: Facts, lifetime: Lifetime | str, floor: int = 0) -> Decision:
    """Pick the tier for ``lifetime`` on a host with ``facts``. ``floor`` is the least tier the
    operator accepts (0..3; `[procs].containment_floor`; 0 accepts any host, even one with no
    tier): a host that offers less than a floor above 0 refuses. A durable process is never contained or torn down, whatever the floor."""
    life = Lifetime(lifetime)
    if life is Lifetime.DURABLE:
        return Decision(life.value, Tier.NONE, False, False, why="durable: left to run on purpose")
    best = facts.best()
    need = max(0, min(int(floor), int(Tier.SCOPE)))
    if need > 0 and best < need:
        return Decision(
            life.value,
            best,
            False,
            False,
            refused=(
                f"containment floor {need} needs tier {need} but this host offers "
                f"{best.name.lower()} ({int(best)}); not falling back"
            ),
        )
    if best is Tier.NONE:  # floor 0 accepts it: nothing to apply, said plainly
        return Decision(life.value, best, False, False, why="no containment tier on this host")
    own_unit = best >= Tier.CGROUP
    return Decision(
        life.value,
        best,
        teardown=life is Lifetime.EPHEMERAL,
        own_unit=own_unit,
        why=f"tier {int(best)} ({best.name.lower()})",
    )


@port
@runtime_checkable
class Containment(Protocol):
    """Probe the host's containment tiers. Home: `ddflow.adapters.contain` (`SystemContainment`);
    fake `FakeContainment`. Single adapter; a second is a bug."""

    def facts(self) -> Facts:
        """What the host offers now. Read-only; never raises (an unreadable fact is False)."""


def _unescape(field: str) -> str:
    """`/proc/self/mounts` writes a space, tab, newline and backslash in a path as `\\040`,
    `\\011`, `\\012` and `\\134`."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), field)


def _cgroup_mounted_read_only(here: Path, table: str | None = None) -> bool:
    """Is the cgroup directory ``here`` on a read-only mount, or not on a cgroup2 mount at all?
    The effective mount is the deepest VISIBLE mount point that is ``here`` or above it: a later
    mount at or above an earlier one's point hides it, and the last entry wins among equals, so a read-only bind placed on
    ``here`` itself counts. Table order stands for mount order: a `mount --move` that reorders
    the tree without reordering the table is beyond what this read-only probe can see (a mount id
    walk of `mountinfo` would be the exact answer). ``table`` is `/proc/self/mounts` text."""
    text = table
    if text is None:
        text = Path("/proc/self/mounts").read_text(encoding="utf-8", errors="replace")
    visible: list[tuple[Path, bool]] = []  # (mount point, read-only or not cgroup2), in table order
    for line in text.splitlines():
        _dev, point, fstype, options, *_ = [*line.split(), "", "", "", ""]
        if not point:
            continue
        mount = Path(_unescape(point))
        # a later mount covers every earlier one at or below its point
        visible = [(m, ro) for m, ro in visible if m != mount and mount not in m.parents]
        visible.append((mount, fstype != "cgroup2" or "ro" in options.split(",")))
    state, best_depth = True, -1
    for mount, read_only in visible:
        if (mount == here or mount in here.parents) and len(mount.parts) >= best_depth:
            best_depth, state = len(mount.parts), read_only
    return state


class SystemContainment:
    """The default adapter: reads `PATH`, the user manager's socket in the runtime dir,
    `/proc/self/cgroup`, `/proc/self/mounts` and `/sys/fs/cgroup`, and starts nothing. The probes
    are read-only, so they say a tier is offered, not that applying it will succeed (a seccomp
    filter can allow reading the subreaper flag and deny setting it): the spawn site that applies
    a tier reports a failure to, and the operator's floor then refuses the run."""

    def facts(self) -> Facts:
        return Facts(
            systemd_user=self._systemd_user(),
            cgroup_delegated=self._cgroup_delegated(),
            subreaper=self._subreaper(),
            process_group=sys.platform != "win32",
        )

    @staticmethod
    def _systemd_user() -> bool:
        runtime = _env.DEFAULT.get("XDG_RUNTIME_DIR", "") or ""
        try:
            return bool(
                _fs.which("systemd-run")
                and runtime
                and Path(runtime, "systemd", "private").is_socket()
            )
        except OSError:
            return False

    @staticmethod
    def _subreaper() -> bool:
        """Linux AND the kernel answers the read-only `PR_GET_CHILD_SUBREAPER` (nothing is set)."""
        if ctypes is None or not sys.platform.startswith("linux"):
            return False
        try:
            got = ctypes.c_int(0)
            libc = ctypes.CDLL(None, use_errno=True)
            return libc.prctl(37, ctypes.byref(got), 0, 0, 0) == 0
        except (OSError, AttributeError):
            return False

    @staticmethod
    def _cgroup_delegated() -> bool:
        try:
            line = next(
                x
                for x in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines()
                if x.startswith("0::")
            )
            here = Path("/sys/fs/cgroup") / line[3:].lstrip("/")
            mine = Path("/proc/self").stat().st_uid  # delegation hands the cgroup to our user
            read_only = _cgroup_mounted_read_only(here)
            return (
                not read_only
                and (here / "cgroup.kill").exists()
                and here.stat().st_uid == mine
                and bool(here.stat().st_mode & 0o200)
            )
        except (OSError, StopIteration):
            return False


#: The one stateless instance callers default to; a test passes `FakeContainment` instead.
DEFAULT = SystemContainment()
