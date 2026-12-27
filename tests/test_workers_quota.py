"""Worker sizing stays within the CPU quota without changing the load reading
(TS-quota-workers), and the perf fingerprint sees a quota set on an ancestor cgroup.

GOVERNS: ddflow/services/workers.py ddflow/services/perf/env.py
"""

from __future__ import annotations

import pytest

from ddflow.adapters.fakes.host_resources import FakeHostResources
from ddflow.adapters.host_resources import Resources
from ddflow.config import Config
from ddflow.services import workers as WK
from ddflow.services.perf import env as E


class Load:
    """A signal source with a given load per core and free memory."""

    def __init__(self, per_core: float) -> None:
        self.per_core = per_core

    def sample(self):
        return {"load": self.per_core, "memory_free_frac": 0.5}


def _cfg() -> Config:
    cfg = Config()
    cfg.ci.min_workers, cfg.ci.max_workers, cfg.ci.workers = 2, 200, "auto"
    cfg.schedule.signals = {"load_per_core": {"high": 0.8}}
    return cfg


def _n(per_core: float, quota: float | None, cores: int = 192, **kw) -> WK.Workers:
    host = FakeHostResources(Resources(cpu_cores=quota))
    return WK.compute(_cfg(), source=Load(per_core), cores=cores, host=host, **kw)


def test_an_idle_host_gets_no_more_workers_than_the_quota_runs():
    got = _n(0.0, 128.0)
    assert got.n == 128, got.inputs
    assert got.inputs["quota_cores"] == 128.0


def test_the_load_reading_is_not_rescaled_by_the_quota():
    """load 0.5 of 192 cores is 96 busy: 128 - 96 = 32. Using the quota AS the core count would
    read 64 busy and start 38."""
    got = _n(0.5, 128.0)
    assert got.n == 32, got.inputs
    assert got.inputs["loadavg"] == 96.0


@pytest.mark.parametrize("per_core", [0.0, 0.2, 0.5, 0.7, 0.79, 1.5])
@pytest.mark.parametrize("quota", [1.0, 64.0, 128.0, 192.0, 500.0, None])
def test_a_host_never_gets_more_workers_than_without_a_quota(per_core, quota):
    assert _n(per_core, quota).n <= _n(per_core, None).n


def test_the_minimum_and_the_suite_floor_still_hold_below_the_quota():
    assert _n(0.9, 1.0).n == 2
    cfg = _cfg()
    cfg.ci.suite_min_workers = 8
    host = FakeHostResources(Resources(cpu_cores=4.0))
    got = WK.compute(cfg, source=Load(0.9), cores=192, host=host, holding_suite=True)
    assert got.n == 8, got.inputs


def test_the_hosts_quota_caps_a_run_whether_or_not_the_core_count_is_given(monkeypatch):
    monkeypatch.setattr(WK.os, "cpu_count", lambda: 192)
    monkeypatch.setattr(WK.HostProbe, "read", lambda self: Resources(cpu_cores=3.0))
    assert WK.compute(_cfg(), source=Load(0.0)).n == 3
    got = WK.compute(_cfg(), source=Load(0.0), cores=192)
    assert got.n == 3, got.inputs


def _reader(files):
    return files.get


def test_a_quota_on_an_ancestor_cgroup_is_a_limit():
    """A systemd host: no root cpu.max, the quota sits on the user slice."""
    read = _reader(
        {
            "/proc/self/cgroup": "0::/user.slice/user-1001.slice/lane.service\n",
            "/sys/fs/cgroup/user.slice/cpu.max": "max 100000\n",
            "/sys/fs/cgroup/user.slice/user-1001.slice/cpu.max": "12800000 100000\n",
            "/sys/fs/cgroup/user.slice/user-1001.slice/lane.service/cpu.max": "max 100000\n",
        }
    )
    assert E.cgroup_state(read) == "limited"


def test_levels_without_a_limit_read_as_unlimited():
    read = _reader(
        {
            "/proc/self/cgroup": "0::/user.slice/lane.service\n",
            "/sys/fs/cgroup/user.slice/cpu.max": "max 100000\n",
            "/sys/fs/cgroup/user.slice/lane.service/memory.max": "max\n",
        }
    )
    assert E.cgroup_state(read) == "unlimited"


@pytest.mark.parametrize("quota,want", [(2.0, 2), (6.0, 6), (500.0, 16), (None, 16)])
def test_the_quota_caps_the_fallback_when_the_load_cannot_be_read(quota, want):
    got = _n(None, quota)
    assert got.n == want, got.inputs
    assert got.inputs["quota_cores"] == quota


@pytest.mark.parametrize(
    "line,path,value",
    [
        ("2:memory:/user.slice/job", "memory/user.slice/job/memory.limit_in_bytes", "1073741824"),
        ("2:memory:/user.slice/job", "memory/user.slice/memory.limit_in_bytes", "1073741824"),
        ("4:cpu,cpuacct:/user.slice/job", "cpu/user.slice/cpu.cfs_quota_us", "200000"),
    ],
)
def test_a_cgroup_v1_limit_below_the_root_is_a_limit(line, path, value):
    files = {
        "/proc/self/cgroup": line + "\n",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes": str(E.V1_UNLIMITED_BYTES),
        "/sys/fs/cgroup/cpu/cpu.cfs_quota_us": "-1",
    }
    assert E.cgroup_state(_reader(files)) == "unlimited"
    assert E.cgroup_state(_reader({**files, f"/sys/fs/cgroup/{path}": value})) == "limited"


def test_without_a_quota_a_load_mark_above_one_still_oversubscribes():
    """`load_per_core.high = 2`: twice the cores, as before this change."""
    cfg = _cfg()
    cfg.schedule.signals = {"load_per_core": {"high": 2.0}}
    none = WK.compute(cfg, source=Load(0.0), cores=8, host=FakeHostResources(Resources()))
    assert none.n == 16, none.inputs
    host = FakeHostResources(Resources(cpu_cores=8.0))
    assert WK.compute(cfg, source=Load(0.0), cores=8, host=host).n == 8


def test_a_co_mounted_v1_cpu_hierarchy_without_an_alias_is_read():
    files = {
        "/proc/self/cgroup": "2:cpu,cpuacct:/user.slice/job\n",
        "/sys/fs/cgroup/cpu,cpuacct/cpu.cfs_quota_us": "-1",
        "/sys/fs/cgroup/cpu,cpuacct/user.slice/cpu.cfs_quota_us": "200000",
    }
    assert E.cgroup_state(_reader(files)) == "limited"
