"""The host ResourceProbe adapter (``core/resources``): Linux, cgroup v2 aware, stdlib only.

Load and the non-Linux memory samplers come from ``infra/signals`` (the one host-signals
source; nothing is sampled twice). On Linux the rest is read from ``/proc`` and
``/sys/fs/cgroup``; on any other platform every field this adapter cannot supply honestly
is ``None`` (unknown), never a made-up number. Every reader is wrapped: a failure yields
``None`` plus a one-line reason, never an exception and never ``0``.
"""

from __future__ import annotations

import re
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ..adapters.host_resources import Resources
from ..adapters.tempscope import system_temp_root
from . import signals as S
from .signals import SignalSource, Unavailable

try:  # Unix only: absent on Windows, where the fd figure is simply unknown
    import resource
except ImportError:  # pragma: no cover - exercised by test with the name unset
    resource = None  # type: ignore[assignment]

#: cgroup v1 reports "no limit" near 2**63; a memory.max above this is not a real cap.
_UNLIMITED_BYTES = 2**60
_CPU_MAX_FIELDS = 2  # cpu.max is "<quota|max> <period>"


#: What a reader may raise for "cannot tell": each becomes an unknown figure with a reason.
_READER_ERRORS = (OSError, ValueError, ArithmeticError, AttributeError, Unavailable)
_STRUCTURAL = ("filesystems", "reasons")


class _Fold:
    """What one read has gathered: known values and the reason for each unknown one."""

    def __init__(self) -> None:
        self.vals: dict[str, object] = {}
        self.reasons: dict[str, str] = {}


def _pct(part: float, whole: float) -> float:
    return round(100.0 * part / whole, 2)


class HostProbe:
    #: Seconds one reader may take before its figure is unknown (a stalled mount must not
    #: hang the whole reading); a caller may set it on the instance.
    timeout_s: float = 5.0

    def __init__(
        self,
        *,
        proc: Path | str = "/proc",
        cgroup: Path | str = "/sys/fs/cgroup",
        paths: Mapping[str, Path | str] | None = None,
        signals: SignalSource | None = None,
        loadavg: Callable[[], float] = S.load_raw,
        ncpu: Callable[[], int | None] | None = None,
        statvfs: Callable[[str], Any] = S.statvfs,
        devof: Callable[[str], int] | None = None,
        nofile: Callable[[], tuple[int, int]] | None = None,
        platform: str | None = None,
    ) -> None:
        self.proc, self.cgroup = Path(proc), Path(cgroup)
        self.paths = dict(paths) if paths is not None else {}
        self.signals = signals
        self.loadavg, self.statvfs, self.ncpu = loadavg, statvfs, ncpu
        self.devof = devof or S.device_of
        self.nofile = nofile
        self.platform = platform if platform is not None else sys.platform

    # -- cgroup v2 -------------------------------------------------------------------
    def _cgroup_dirs(self) -> list[Path]:
        """Own cgroup directory then its ancestors up to the mount root."""
        rel = ""
        try:
            for line in (self.proc / "self" / "cgroup").read_text(encoding="utf-8").splitlines():
                if line.startswith("0::"):
                    rel = line[3:].strip()
        except OSError:
            pass
        parts = [p for p in rel.split("/") if p]
        # the process's own level first, then EVERY ancestor up to the root (bounded by the
        # kernel's own cgroup depth), so the tightest limit anywhere in the chain is seen
        return [self.cgroup.joinpath(*parts[:n]) for n in range(len(parts), -1, -1)]

    def _cg_values(self, name: str) -> list[str]:
        out = []
        for d in self._cgroup_dirs():
            try:
                out.append((d / name).read_text(encoding="utf-8").strip())
            except OSError:
                continue
        return out

    def _cg_first(self, name: str) -> str | None:
        vals = self._cg_values(name)
        return vals[0] if vals else None

    def _quota_cores(self) -> float | None:
        best: float | None = None
        for text in self._cg_values("cpu.max"):
            parts = text.split()
            if (
                len(parts) == _CPU_MAX_FIELDS
                and parts[0] != "max"
                and parts[0].isdigit()
                and parts[1].isdigit()
            ):
                period = int(parts[1])
                if period > 0:
                    c = int(parts[0]) / period
                    best = c if best is None else min(best, c)
        return best

    def throttle_counts(self) -> dict[str, tuple[int, int]]:
        """``(quota periods so far, how many of them ran out of quota)`` of each cgroup level that
        has a CPU quota, the process's own and every one above; empty without one."""
        out: dict[str, tuple[int, int]] = {}
        for d in self._cgroup_dirs():
            try:
                lines = (d / "cpu.stat").read_text(encoding="utf-8").splitlines()
                stat = {k: int(v) for k, _, v in (line.partition(" ") for line in lines)}
            except (OSError, ValueError):
                continue
            if stat.get("nr_periods", 0) > 0:
                out[str(d)] = (stat["nr_periods"], stat.get("nr_throttled", 0))
        return out

    def _effective_cores(self) -> float:
        quota = self._quota_cores()
        if quota is not None and quota > 0:
            return quota
        if self.ncpu is not None:
            n = self.ncpu()
        else:
            n = S.usable_cpus()
        if not n:
            raise Unavailable("no core count")
        return float(n)

    # -- readers ---------------------------------------------------------------------
    def _cpu(self) -> tuple[float, float]:
        cores = self._effective_cores()
        return _pct(self.loadavg(), cores), round(cores, 3)

    def _psi(self, name: str) -> float:
        text = (self.proc / "pressure" / name).read_text(encoding="utf-8")
        m = re.search(r"^some\s.*?avg10=([0-9.]+)", text, re.MULTILINE)
        if not m:
            raise Unavailable(f"pressure/{name} has no 'some avg10'")
        return float(m.group(1))

    def _memory(self) -> float:
        avail_kib, total_kib = S.linux_meminfo_kib(self.proc / "meminfo")
        avail, total = avail_kib * 1024, total_kib * 1024
        # (available bytes, total bytes) of the host and of each limited cgroup level, each
        # level's limit paired with ITS OWN usage; the tightest (least available) binds.
        levels = [(avail, total)]
        for d in self._cgroup_dirs():
            try:
                mx = (d / "memory.max").read_text(encoding="utf-8").strip()
                cur = (d / "memory.current").read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if mx.isdigit() and cur.isdigit() and 0 < int(mx) < _UNLIMITED_BYTES:
                levels.append((max(int(mx) - int(cur), 0), int(mx)))
        free, whole = min(levels, key=lambda lv: (lv[0], lv[1]))
        return _pct(free, whole)

    def _pids(self) -> float:
        """The tightest level binds: the highest used share over every limited cgroup."""
        worst: float | None = None
        for d in self._cgroup_dirs():
            try:
                mx = (d / "pids.max").read_text(encoding="utf-8").strip()
                cur = (d / "pids.current").read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if mx.isdigit() and cur.isdigit() and int(mx) > 0:
                share = _pct(int(cur), int(mx))
                worst = share if worst is None else max(worst, share)
        if worst is None:
            raise Unavailable("no pids limit")
        return worst

    def _fds(self) -> float:
        if resource is None and self.nofile is None:
            raise Unavailable("no resource module on this platform")
        soft = (self.nofile or (lambda: resource.getrlimit(resource.RLIMIT_NOFILE)))()[0]
        if soft <= 0 or soft >= _UNLIMITED_BYTES:
            raise Unavailable("no fd limit")
        return _pct(S.open_fd_count(self.proc / "self" / "fd"), soft)

    def _filesystems(self) -> dict[str, dict[str, float | None]]:
        roots = dict(self.paths)
        seen: dict[int, str] = {}
        out: dict[str, dict[str, float | None]] = {}
        for role, path in roots.items():
            try:
                dev = self.devof(str(path))
                if dev in seen:
                    if seen[dev] in out:
                        out[role] = dict(out[seen[dev]])  # same device: same measurement
                    continue
                st = self.statvfs(str(path))
                seen[dev] = role  # remembered only once the device was really measured
            except (OSError, AttributeError):  # AttributeError: no os.statvfs (Windows)
                continue
            used_blocks = st.f_blocks - st.f_bfree
            denom = used_blocks + st.f_bavail  # df's own definition of "use%"
            disk = _pct(used_blocks, denom) if denom > 0 else None
            inode = _pct(st.f_files - st.f_ffree, st.f_files) if st.f_files > 0 else None
            out[role] = {"disk_used_pct": disk, "inode_used_pct": inode}
        if not out:
            raise Unavailable("no filesystem could be measured")
        return out

    def _bounded(self, fn: Callable[[], object]) -> object:
        """Run one reader in a daemon thread and give up after ``timeout_s``: a blocking read
        (an unreachable network mount) becomes an unknown figure, never a hung command."""
        box: dict[str, object] = {}

        def run() -> None:
            try:
                box["value"] = fn()
            except _READER_ERRORS as exc:  # handed back to the caller's guard
                box["error"] = exc

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(self.timeout_s)
        if worker.is_alive():
            raise Unavailable(f"timed out after {self.timeout_s:g}s (a stalled filesystem?)")
        if "error" in box:
            raise box["error"]  # type: ignore[misc]
        if "value" not in box:
            raise Unavailable("the reader failed unexpectedly")
        return box["value"]

    # -- port ------------------------------------------------------------------------
    def _guard(self, out: _Fold, names: tuple[str, ...], fn: Callable[[], object]) -> object | None:
        try:
            return self._bounded(fn)
        except _READER_ERRORS as exc:  # unknown
            why = str(exc) if isinstance(exc, Unavailable) else f"{type(exc).__name__}: {exc}"
            for n in names:
                out.reasons[n] = " ".join(why.split())[:160] or type(exc).__name__
            return None

    def _read_linux(self, out: _Fold) -> None:
        cpu = self._guard(out, ("cpu_pct", "cpu_cores"), self._cpu)
        if cpu:
            out.vals["cpu_pct"], out.vals["cpu_cores"] = cpu  # type: ignore[misc]
        for key, name in (("psi_cpu", "cpu"), ("psi_io", "io"), ("psi_mem", "memory")):
            out.vals[key] = self._guard(out, (key,), lambda n=name: self._psi(n))
        out.vals["mem_available_pct"] = self._guard(out, ("mem_available_pct",), self._memory)
        out.vals["pids_used_pct"] = self._guard(out, ("pids_used_pct",), self._pids)
        out.vals["fd_used_pct"] = self._guard(out, ("fd_used_pct",), self._fds)

    def _read_other(self, out: _Fold) -> None:
        """Another platform: only what the shared signals source supplies; the rest unknown."""
        src = self.signals if self.signals is not None else S.HostSignals()
        sample = src.sample()
        load, free = sample.get("load"), sample.get("memory_free_frac")
        if load is not None:
            # the shared source's "load" is ALREADY per core (loadavg1 / cpu_count)
            out.vals["cpu_pct"] = round(load * 100.0, 2)
            n = (self.ncpu or S.cpu_count)()
            out.vals["cpu_cores"] = float(n) if n else None
        else:
            out.reasons["cpu_pct"] = src.reasons.get("load", "no load signal")
        if free is not None:
            out.vals["mem_available_pct"] = round(free * 100.0, 2)
        else:
            out.reasons["mem_available_pct"] = src.reasons.get(
                "memory_free_frac", "no memory signal"
            )
        for n in ("psi_cpu", "psi_io", "psi_mem", "pids_used_pct", "fd_used_pct"):
            out.reasons[n] = f"not measured on {self.platform}"

    def read(self) -> Resources:
        out = _Fold()
        if self.platform.startswith("linux"):
            self._read_linux(out)
        else:
            self._read_other(out)
        fs = (
            self._guard(out, ("disk_used_pct", "inode_used_pct"), self._filesystems)
            if self.paths
            else None
        )
        filesystems: dict[str, dict[str, float | None]] = fs or {}  # type: ignore[assignment]
        for key in ("disk_used_pct", "inode_used_pct"):
            nums = [v[key] for v in filesystems.values() if v.get(key) is not None]
            if nums:
                out.vals[key] = max(nums)  # type: ignore[type-var]
        for name in Resources.__dataclass_fields__:
            if name not in _STRUCTURAL and out.vals.get(name) is None:
                out.reasons.setdefault(name, "unknown")
        known = {k: v for k, v in out.vals.items() if v is not None}
        return Resources(**known, filesystems=filesystems, reasons=out.reasons)  # type: ignore[arg-type]


def throttled_share(
    before: Mapping[str, tuple[int, int]], after: Mapping[str, tuple[int, int]]
) -> float | None:
    """The share (0 to 1) of the quota periods between two `HostProbe.throttle_counts` in which the
    CPU quota ran out, at the level where it ran out most; None when no quota was counted."""
    shares = [
        (after[level][1] - ran_out) / (after[level][0] - periods)
        for level, (periods, ran_out) in before.items()
        if level in after and after[level][0] > periods
    ]
    return min(1.0, max(0.0, *shares)) if shares else None


def usable_cores() -> float:
    """The cores this process may use, as `cpu_pct` counts them: the tightest cgroup quota, else the
    scheduler affinity, else the machine's count. The one figure for the pressure level and the
    parallelism governor (operator, Q298af1e21f: "both use the usable cores"; B7f61ec637e)."""
    return HostProbe()._effective_cores()


def default_probe(repo: Path | str, worktrees: Path | str | None = None) -> HostProbe:
    """The probe for this host: the repo, its worktree root and the temp dir are measured."""
    paths: dict[str, Path | str] = {"repo": repo, "tmp": str(system_temp_root())}
    if worktrees is not None and Path(worktrees).exists():
        paths["worktree"] = worktrees
    return HostProbe(paths=paths)
