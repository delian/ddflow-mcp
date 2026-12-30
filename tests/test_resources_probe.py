"""ResourceProbe port, Linux/cgroup-v2 adapter and fake (RES-probe-port)."""

from __future__ import annotations

import os
from pathlib import Path

from ddflow.adapters.fakes.host_resources import FakeHostResources as FakeProbe
from ddflow.adapters.host_resources import FIELDS, Resources
from ddflow.adapters.host_resources import HostResources as ResourceProbe
from ddflow.infra.hostprobe import HostProbe
from ddflow.infra.signals import FakeSource


def _proc(tmp: Path, *, meminfo="MemTotal: 1000 kB\nMemAvailable: 400 kB\n", psi=True) -> Path:
    proc = tmp / "proc"
    proc.mkdir()
    (proc / "meminfo").write_text(meminfo)
    (proc / "self").mkdir()
    (proc / "self" / "cgroup").write_text("0::/\n")
    if psi:
        (proc / "pressure").mkdir()
        for n, v in (("cpu", "1.50"), ("io", "2.25"), ("memory", "0.00")):
            (proc / "pressure" / n).write_text(
                f"some avg10={v} avg60=0.00 avg300=0.00 total=1\n"
                "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
            )
    return proc


def _probe(tmp: Path, *, cores=12, load=6.0, cgroup=None, proc=None, **kw) -> HostProbe:
    cg = tmp / "cg"
    cg.mkdir(exist_ok=True)
    for name, text in (cgroup or {}).items():
        (cg / name).write_text(text)
    return HostProbe(
        proc=proc or _proc(tmp),
        cgroup=cg,
        paths={"repo": tmp},
        loadavg=lambda: load,
        ncpu=lambda: cores,
        platform="linux",
        **kw,
    )


def test_fake_probe_returns_its_script_and_satisfies_the_port():
    fake = FakeProbe(Resources(cpu_pct=12.0))
    assert isinstance(fake, ResourceProbe)
    assert fake.read().cpu_pct == 12.0
    assert fake.read().mem_available_pct is None


def test_every_field_is_none_by_default_never_zero():
    r = Resources()
    assert all(getattr(r, f) is None for f in FIELDS)
    assert set(r.to_dict()) >= set(FIELDS)


def test_same_loadavg_on_12_and_48_cores_gives_different_cpu_pct(tmp_path):
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    a_dir.mkdir()
    b_dir.mkdir()
    a = _probe(a_dir, cores=12, load=12.0)
    b = _probe(b_dir, cores=48, load=12.0)
    assert a.read().cpu_pct == 100.0
    assert b.read().cpu_pct == 25.0


def test_cgroup_cpu_max_sets_effective_cores(tmp_path):
    p = _probe(tmp_path, cores=48, load=1.0, cgroup={"cpu.max": "200000 100000\n"})
    r = p.read()
    assert r.cpu_cores == 2.0
    assert r.cpu_pct == 50.0


def test_cgroup_cpu_max_unlimited_falls_back_to_affinity(tmp_path):
    r = _probe(tmp_path, cores=8, load=4.0, cgroup={"cpu.max": "max 100000\n"}).read()
    assert r.cpu_cores == 8.0 and r.cpu_pct == 50.0


def test_missing_pressure_is_none_not_zero(tmp_path):
    r = _probe(tmp_path, proc=_proc(tmp_path, psi=False)).read()
    assert r.psi_cpu is None and r.psi_io is None and r.psi_mem is None


def test_pressure_reads_avg10_of_the_some_line(tmp_path):
    r = _probe(tmp_path).read()
    assert (r.psi_cpu, r.psi_io, r.psi_mem) == (1.5, 2.25, 0.0)


def test_memory_available_pct_from_meminfo(tmp_path):
    assert _probe(tmp_path).read().mem_available_pct == 40.0


def test_cgroup_memory_max_clamps_the_host_figure(tmp_path):
    # host 900 of 1000 kB available; the cgroup holds 100 kB of its 500 kB limit: 80% free
    cg = {"memory.max": str(500 * 1024) + "\n", "memory.current": str(100 * 1024) + "\n"}
    meminfo = "MemTotal: 1000 kB\nMemAvailable: 900 kB\n"
    r = _probe(tmp_path, cgroup=cg, proc=_proc(tmp_path, meminfo=meminfo)).read()
    assert r.mem_available_pct == 80.0


def test_unreadable_meminfo_is_none(tmp_path):
    r = _probe(tmp_path, proc=_proc(tmp_path, meminfo="garbage\n")).read()
    assert r.mem_available_pct is None
    assert "mem_available_pct" in r.reasons


def test_disk_and_inode_use_for_the_repo_filesystem(tmp_path):
    r = _probe(tmp_path).read()
    assert r.disk_used_pct is not None and 0.0 <= r.disk_used_pct <= 100.0
    assert r.inode_used_pct is None or 0.0 <= r.inode_used_pct <= 100.0


def test_filesystems_are_deduped_by_device_and_worst_wins(tmp_path):
    seen: list[str] = []

    def fake_statvfs(path):
        seen.append(str(path))
        return os.statvfs_result((4096, 4096, 100, 40, 40, 1000, 900, 900, 0, 255))

    p = _probe(tmp_path, statvfs=fake_statvfs, devof=lambda path: 7)
    p.paths = {"repo": tmp_path, "worktree": tmp_path, "tmp": tmp_path}
    r = p.read()
    assert len(seen) == 1  # one device, statted once
    assert r.disk_used_pct == 60.0
    assert r.inode_used_pct == 10.0


def test_pids_headroom_from_cgroup(tmp_path):
    r = _probe(tmp_path, cgroup={"pids.max": "200\n", "pids.current": "50\n"}).read()
    assert r.pids_used_pct == 25.0


def test_pids_max_unlimited_is_none(tmp_path):
    r = _probe(tmp_path, cgroup={"pids.max": "max\n", "pids.current": "50\n"}).read()
    assert r.pids_used_pct is None


def test_non_linux_reports_unknown_not_wrong_numbers(tmp_path):
    src = FakeSource({"load": 0.5, "memory_free_frac": 0.25})
    p = HostProbe(platform="darwin", signals=src, paths={}, ncpu=lambda: 10)
    r = p.read()
    assert r.cpu_pct == 50.0
    assert r.mem_available_pct == 25.0
    assert r.psi_cpu is None and r.psi_io is None and r.psi_mem is None
    assert r.pids_used_pct is None and r.disk_used_pct is None


def test_non_linux_without_any_signal_is_all_unknown():
    p = HostProbe(platform="plan9", signals=FakeSource({}), paths={})
    r = p.read()
    assert all(getattr(r, f) is None for f in FIELDS)


def test_a_failing_reader_degrades_to_none_with_a_reason(tmp_path):
    def boom():
        raise OSError("nope")

    r = HostProbe(
        proc=_proc(tmp_path),
        cgroup=tmp_path,
        paths={},
        loadavg=boom,
        ncpu=lambda: 4,
        platform="linux",
    ).read()
    assert r.cpu_pct is None and "cpu_pct" in r.reasons


def test_the_resources_command_prints_the_fake_probes_payload_as_json(
    tmp_path, monkeypatch, capsys
):
    import json

    from ddflow.api.reporting import hostview as RR
    from ddflow.surfaces.cli import main

    monkeypatch.chdir(tmp_path)  # not the real project, where a command keeps its log
    monkeypatch.setattr(RR, "_PROBE_FACTORY", lambda repo, wt: FakeProbe(Resources(cpu_pct=33.0)))
    main(["--repo", str(tmp_path), "resources", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["cpu_pct"] == 33.0
    assert data["mem_available_pct"] is None


def test_without_the_resource_module_the_fd_figure_is_unknown(tmp_path, monkeypatch):
    from ddflow.infra import hostprobe

    monkeypatch.setattr(hostprobe, "resource", None)
    r = _probe(tmp_path).read()
    assert r.fd_used_pct is None and "fd_used_pct" in r.reasons
    assert r.cpu_pct is not None


def _two_level_memory(tmp_path, parent_used_mib):
    proc = _proc(tmp_path, meminfo="MemTotal: 104857600 kB\nMemAvailable: 94371840 kB\n")
    (proc / "self" / "cgroup").write_text("0::/a/b\n")
    cg = tmp_path / "cg"
    (cg / "a" / "b").mkdir(parents=True)
    mib = 1024 * 1024
    (cg / "a" / "memory.max").write_text(str(8 * 1024 * mib))
    (cg / "a" / "memory.current").write_text(str(parent_used_mib * mib))
    (cg / "a" / "b" / "memory.max").write_text(str(1024 * mib))
    (cg / "a" / "b" / "memory.current").write_text(str(100 * mib))
    return HostProbe(
        proc=proc, cgroup=cg, paths={}, loadavg=lambda: 1.0, ncpu=lambda: 4, platform="linux"
    ).read()


def test_each_cgroup_level_pairs_its_limit_with_its_own_usage(tmp_path):
    # host has 90 GiB free; /a has 1 GiB left, /a/b has 924 MiB left: the child binds, and its
    # own usage (100 of 1024 MiB) gives 90.2%, not 0% from pairing its limit with /a's usage
    r = _two_level_memory(tmp_path, 7 * 1024)
    assert r.mem_available_pct is not None and 90.0 < r.mem_available_pct < 90.5


def test_a_tighter_parent_level_binds_the_memory_figure(tmp_path):
    # /a has only 51 MiB left (of 8 GiB), less than /a/b's 924 MiB: the parent binds
    r = _two_level_memory(tmp_path, 8 * 1024 - 51)
    assert r.mem_available_pct is not None and 0.5 < r.mem_available_pct < 0.7


def test_a_deep_cgroup_path_keeps_its_own_innermost_levels(tmp_path):
    proc = _proc(tmp_path)
    names = [f"d{i}" for i in range(20)]
    (proc / "self" / "cgroup").write_text("0::/" + "/".join(names) + "\n")
    cg = tmp_path / "cg"
    leaf = cg.joinpath(*names)
    leaf.mkdir(parents=True)
    (leaf / "cpu.max").write_text("200000 100000\n")
    r = HostProbe(
        proc=proc, cgroup=cg, paths={}, loadavg=lambda: 1.0, ncpu=lambda: 48, platform="linux"
    ).read()
    assert r.cpu_cores == 2.0


def test_roles_on_one_device_share_the_measurement(tmp_path):
    def fake_statvfs(path):
        return os.statvfs_result((4096, 4096, 100, 40, 40, 1000, 900, 900, 0, 255))

    p = _probe(tmp_path, statvfs=fake_statvfs, devof=lambda path: 7)
    p.paths = {"repo": tmp_path, "worktree": tmp_path, "tmp": tmp_path}
    fs = p.read().filesystems
    assert set(fs) == {"repo", "worktree", "tmp"}
    assert fs["tmp"]["disk_used_pct"] == fs["repo"]["disk_used_pct"] == 60.0


def test_a_deep_cgroup_path_still_sees_the_root_limit(tmp_path):
    proc = _proc(tmp_path)
    names = [f"d{i}" for i in range(40)]
    (proc / "self" / "cgroup").write_text("0::/" + "/".join(names) + "\n")
    cg = tmp_path / "cg"
    cg.joinpath(*names).mkdir(parents=True)
    (cg / "cpu.max").write_text("200000 100000\n")
    (cg / "memory.max").write_text(str(100 * 1024) + "\n")
    (cg / "memory.current").write_text(str(10 * 1024) + "\n")
    r = HostProbe(
        proc=proc, cgroup=cg, paths={}, loadavg=lambda: 1.0, ncpu=lambda: 48, platform="linux"
    ).read()
    assert r.cpu_cores == 2.0
    assert r.mem_available_pct == 90.0


def test_pids_headroom_reports_the_tightest_ancestor(tmp_path):
    proc = _proc(tmp_path)
    (proc / "self" / "cgroup").write_text("0::/a\n")
    cg = tmp_path / "cg"
    (cg / "a").mkdir(parents=True)
    (cg / "a" / "pids.max").write_text("1000")
    (cg / "a" / "pids.current").write_text("10")
    (cg / "pids.max").write_text("20")
    (cg / "pids.current").write_text("19")
    r = HostProbe(
        proc=proc, cgroup=cg, paths={}, loadavg=lambda: 1.0, ncpu=lambda: 4, platform="linux"
    ).read()
    assert r.pids_used_pct == 95.0


def test_a_failed_first_measurement_does_not_hide_the_same_device(tmp_path):
    calls = []

    def flaky(path):
        calls.append(path)
        if len(calls) == 1:
            raise OSError("gone")
        return os.statvfs_result((4096, 4096, 100, 40, 40, 1000, 900, 900, 0, 255))

    p = _probe(tmp_path, statvfs=flaky, devof=lambda path: 7)
    p.paths = {"repo": tmp_path, "worktree": tmp_path}
    assert set(p.read().filesystems) == {"worktree"}


def test_a_deep_path_keeps_a_binding_intermediate_limit(tmp_path):
    proc = _proc(tmp_path)
    names = [f"d{i}" for i in range(30)]
    (proc / "self" / "cgroup").write_text("0::/" + "/".join(names) + "\n")
    cg = tmp_path / "cg"
    cg.joinpath(*names).mkdir(parents=True)
    mid = cg.joinpath(*names[:2])
    (mid / "pids.max").write_text("2")
    (mid / "pids.current").write_text("1")
    r = HostProbe(
        proc=proc, cgroup=cg, paths={}, loadavg=lambda: 1.0, ncpu=lambda: 4, platform="linux"
    ).read()
    assert r.pids_used_pct == 50.0


def test_a_missing_statvfs_leaves_disk_unknown_without_raising(tmp_path):
    def no_statvfs(path):
        raise AttributeError("module 'os' has no attribute 'statvfs'")

    r = _probe(tmp_path, statvfs=no_statvfs).read()
    assert r.disk_used_pct is None and r.cpu_pct is not None


def test_an_all_unknown_reading_exits_2_and_a_partial_one_exits_0(tmp_path, monkeypatch, capsys):
    from ddflow.api.reporting import hostview as RR
    from ddflow.surfaces.cli import main

    monkeypatch.chdir(tmp_path)  # not the real project, where a command keeps its log
    monkeypatch.setattr(RR, "_PROBE_FACTORY", lambda repo, wt: FakeProbe())
    assert main(["--repo", str(tmp_path), "resources", "--json"]) == 2
    monkeypatch.setattr(RR, "_PROBE_FACTORY", lambda repo, wt: FakeProbe(Resources(cpu_pct=1.0)))
    assert main(["--repo", str(tmp_path), "resources", "--json"]) == 0


def test_a_stalled_reader_becomes_unknown_and_the_rest_survive(tmp_path):
    import threading

    gate = threading.Event()

    def stalled(path):
        gate.wait(30)
        return os.statvfs_result((4096, 4096, 100, 40, 40, 1000, 900, 900, 0, 255))

    p = _probe(tmp_path, statvfs=stalled)
    p.timeout_s = 0.2
    try:
        r = p.read()
    finally:
        gate.set()
    assert r.disk_used_pct is None and "timed out" in r.reasons["disk_used_pct"]
    assert r.cpu_pct is not None and r.mem_available_pct == 40.0
