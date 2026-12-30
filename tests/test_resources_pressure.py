"""One pressure level (ok/busy/overloaded) over a Resources reading (RES-pressure-level)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ddflow.adapters.host_resources import Resources
from ddflow.config import Config
from ddflow.config_sections.resources import ResourcesConfig
from ddflow.core.resources import LEVELS, Marks, pressure
from ddflow.services import resourcepressure as RP

ALWAYS = True  # scans the package source (the getloadavg census), so a selected run keeps it
DEFAULTS = {k: getattr(ResourcesConfig(), k) for k in ResourcesConfig.__dataclass_fields__}
ROOT = Path(__file__).resolve().parents[1]
MARKS = Marks(
    cpu=(60.0, 80.0),
    psi=(10.0, 30.0),
    mem_available=(25.0, 10.0),
    disk=(85.0, 93.0),
    inode=(85.0, 95.0),
    pids=(80.0, 95.0),
    fd=(80.0, 95.0),
)

# (field, value just under busy, at busy, at overloaded)
CASES = [
    ("cpu_pct", 59.0, 60.0, 80.0),
    ("psi_cpu", 9.0, 10.0, 30.0),
    ("psi_io", 9.0, 10.0, 30.0),
    ("psi_mem", 9.0, 10.0, 30.0),
    ("mem_available_pct", 26.0, 25.0, 10.0),
    ("disk_used_pct", 84.0, 85.0, 93.0),
    ("inode_used_pct", 84.0, 85.0, 95.0),
    ("pids_used_pct", 79.0, 80.0, 95.0),
    ("fd_used_pct", 79.0, 80.0, 95.0),
]


@pytest.mark.parametrize(("field", "under", "busy", "over"), CASES)
def test_each_signal_moves_the_level_at_its_marks(field, under, busy, over):
    assert pressure(Resources(**{field: under}), MARKS).level == "ok"
    got = pressure(Resources(**{field: busy}), MARKS)
    assert got.level == "busy" and got.signal == field
    got = pressure(Resources(**{field: over}), MARKS)
    assert got.level == "overloaded" and got.signal == field
    assert str(over).rstrip("0").rstrip(".") in got.hint or field in got.hint


def test_unknown_everywhere_stays_ok_and_says_nothing_was_measured():
    got = pressure(Resources(), MARKS)
    assert got.level == "ok" and got.signal == ""
    assert got.unknown == len(CASES)


def test_an_unknown_signal_never_raises_the_level():
    got = pressure(Resources(cpu_pct=10.0, psi_cpu=None, disk_used_pct=None), MARKS)
    assert got.level == "ok"


def test_the_worst_signal_wins_and_is_named():
    r = Resources(cpu_pct=65.0, disk_used_pct=94.0, mem_available_pct=20.0)
    got = pressure(r, MARKS)
    assert got.level == "overloaded" and got.signal == "disk_used_pct"
    assert "ddflow cleanup" in got.hint and "94" in got.hint


def test_levels_are_ordered():
    assert LEVELS == ("ok", "busy", "overloaded")


def test_cpu_hint_says_to_defer_full_test_runs():
    got = pressure(Resources(cpu_pct=85.0), MARKS)
    assert "defer full test runs" in got.hint


def test_default_cpu_marks_read_the_governors_load_per_core_marks():
    marks = RP.marks_from({"load_per_core": {"low": 0.6, "high": 0.8}}, DEFAULTS)
    assert marks.cpu == (60.0, 80.0)


def test_a_config_override_changes_the_level():
    base = DEFAULTS
    r = Resources(cpu_pct=70.0)
    gov = {"load_per_core": {"low": 0.6, "high": 0.8}}
    assert pressure(r, RP.marks_from(gov, base)).level == "busy"
    tight = {**base, "cpu_busy_pct": 50.0, "cpu_overloaded_pct": 65.0}
    assert pressure(r, RP.marks_from(gov, tight)).level == "overloaded"


def _marks(given: dict[str, float]) -> Marks:
    return RP.marks_from({}, {**DEFAULTS, **given}, given)


def test_the_loaded_config_says_which_marks_were_set(tmp_path):
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text(
        "[resources]\ndisk_busy_pct = 95.0\ndisk_overloaded_pct = 93.0\ninode_busy_pct = 97.0\n"
        "mem_available_overloaded_pct = 40.0\n"
    )
    marks = RP.marks_of(Config.load(tmp_path))
    assert marks.disk == (93.0, 93.0), "both set: the stricter one"
    assert marks.inode == (97.0, 97.0), "only busy set: the default gives way"
    assert marks.mem_available == (40.0, 40.0), "only overloaded set: the default gives way"


@pytest.mark.parametrize(
    "stem,over,value",
    [("disk", 80.0, 83.0), ("inode", 70.0, 75.0), ("psi", 5.0, 7.0), ("mem_available", 40.0, 35.0)],
)
def test_an_overloaded_mark_stricter_than_the_busy_default_counts(stem, over, value):
    """Bug B2e1c21be43: the user set only the overloaded mark, past which the figure is; the busy
    default, which nobody chose, moved it back and the level read ok."""
    marks = _marks({f"{stem}_overloaded_pct": over})
    assert getattr(marks, stem) == (over, over), "busy moves to the mark that was set"
    field = {"disk": "disk_used_pct", "inode": "inode_used_pct", "psi": "psi_cpu"}.get(
        stem, "mem_available_pct"
    )
    got = pressure(Resources(**{field: value}), marks)
    assert (got.level, got.signal) == ("overloaded", field)


def test_a_cpu_overloaded_mark_stricter_than_the_governors_busy_mark_counts():
    gov = {"load_per_core": {"low": 0.6, "high": 0.8}}
    marks = RP.marks_from(gov, {**DEFAULTS, "cpu_overloaded_pct": 50.0})
    assert marks.cpu == (50.0, 50.0)
    assert pressure(Resources(cpu_pct=55.0), marks).level == "overloaded"


def test_a_busy_mark_set_later_than_the_overloaded_default_is_kept():
    """The other way round: somebody raised busy only. The default gives way there too."""
    marks = _marks({"disk_busy_pct": 95.0, "mem_available_busy_pct": 5.0})
    assert marks.disk == (95.0, 95.0) and marks.mem_available == (5.0, 5.0)
    gov = {"load_per_core": {"low": 0.6, "high": 0.8}}
    assert RP.marks_from(gov, {**DEFAULTS, "cpu_busy_pct": 90.0}).cpu == (90.0, 90.0)


def test_with_both_marks_set_and_inverted_the_stricter_one_counts():
    assert _marks({"disk_busy_pct": 90.0, "disk_overloaded_pct": 80.0}).disk == (80.0, 80.0)
    same_as_shipped = {"disk_busy_pct": 95.0, "disk_overloaded_pct": 93.0}
    assert _marks(same_as_shipped).disk == (93.0, 93.0), "set, though to the default's value"


def test_marks_in_their_order_are_left_as_they_are():
    marks = RP.marks_from({}, {**DEFAULTS, "disk_busy_pct": 70.0, "disk_overloaded_pct": 80.0})
    assert marks.disk == (70.0, 80.0) and marks.mem_available == (25.0, 10.0)


def test_zero_override_means_follow_the_governor_not_zero_percent():
    base = {**DEFAULTS, "cpu_busy_pct": 0.0, "cpu_overloaded_pct": 0.0}
    gov = {"load_per_core": {"low": 0.15, "high": 0.75}}
    assert RP.marks_from(gov, base).cpu == (15.0, 75.0)


def test_services_have_no_second_loadavg_reader():
    """The host load is read in infra/signals (and the probe built on it); the services that
    already called os.getloadavg are the baseline, and the set only shrinks."""
    baseline = {
        "ddflow/services/repro_facts.py",
        "ddflow/services/perf/env.py",
        "ddflow/services/flakes.py",
        "ddflow/services/reprocheck.py",
    }
    found = {
        str(p.relative_to(ROOT))
        for p in (ROOT / "ddflow" / "services").rglob("*.py")
        if re.search(r"\bgetloadavg\b", p.read_text("utf-8"))
    }
    assert found <= baseline, (
        f"a new os.getloadavg call site in services: {sorted(found - baseline)}"
    )


def test_the_resources_payload_carries_the_level_the_signal_and_the_hint(
    tmp_path, monkeypatch, capsys
):
    import json

    from ddflow.adapters.fakes.host_resources import FakeHostResources
    from ddflow.api.reporting import hostview as HV
    from ddflow.surfaces.cli import main

    monkeypatch.chdir(tmp_path)  # not the real project, where a command keeps its log
    monkeypatch.setattr(
        HV, "_PROBE_FACTORY", lambda repo, wt: FakeHostResources(Resources(disk_used_pct=94.0))
    )
    main(["--repo", str(tmp_path), "resources", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["level"] == "overloaded" and data["signal"] == "disk_used_pct"
    assert "ddflow cleanup" in data["hint"]


def test_without_load_marks_the_cpu_default_follows_the_governors_shipped_marks():
    from ddflow.config_sections.schedule import SHIPPED_MARKS

    got = RP.marks_from({}, DEFAULTS).cpu
    gov = SHIPPED_MARKS["load_per_core"]
    assert got == (gov["low"] * 100.0, gov["high"] * 100.0)


@pytest.mark.parametrize("quota,want", [("12800000 100000", 78.12), ("max 100000", 52.08)])
def test_the_level_and_the_governor_read_one_load_alike(tmp_path, monkeypatch, quota, want):
    """Bug B7f61ec637e (operator, Q298af1e21f: both use the usable cores): a load of 100 on 192 cpus of
    which the quota allows 128 was 78% to the one and 0.52 to the other, against the same marks."""
    from types import SimpleNamespace

    from ddflow.infra import hostprobe as H
    from ddflow.infra import signals as S
    from ddflow.services import flowstate, ticks

    proc, cgroup = tmp_path / "proc", tmp_path / "cgroup"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "cgroup").write_text("0::/unit\n")
    (cgroup / "unit").mkdir(parents=True)
    (cgroup / "unit" / "cpu.max").write_text(quota)
    monkeypatch.setattr(S, "load_raw", lambda: 100.0)
    monkeypatch.setattr(S.os, "cpu_count", lambda: 192)
    monkeypatch.setattr(S, "usable_cpus", lambda: 192)
    probe = H.HostProbe(proc=proc, cgroup=cgroup, loadavg=S.load_raw, platform="linux")
    monkeypatch.setattr(H, "HostProbe", lambda: probe)
    seen = {}

    def sample(_ctx, source):
        seen["load"] = source.sample()["load"]
        return SimpleNamespace(unavailable=False, written=True, reason="")

    monkeypatch.setattr(flowstate, "sample_if_due", sample)
    ctx = SimpleNamespace(repo=tmp_path, cfg=None, state=None, events=[], expired=lambda: False)
    ticks.flow_sample(ctx)
    assert probe.read().cpu_pct == want
    assert round(seen["load"] * 100, 2) == want


def test_the_suite_limit_and_the_worker_count_keep_the_machines_cores(monkeypatch):
    """They turn the figure back into a load average with the machine's count, so it must be over that."""
    from ddflow.infra import signals as S

    monkeypatch.setattr(S, "load_raw", lambda: 96.0)
    monkeypatch.setattr(S.os, "cpu_count", lambda: 192)
    assert S.HostSignals().sample()["load"] == 0.5
