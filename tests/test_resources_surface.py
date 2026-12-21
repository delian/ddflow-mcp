"""The one-line host field (RES-surface-compact): format at each level, cache, and surfaces."""

from __future__ import annotations

import pytest

from ddflow.adapters.fakes.host_resources import FakeHostResources
from ddflow.adapters.host_resources import Resources
from ddflow.config import Config
from ddflow.core.resources import Marks, compact, pressure
from ddflow.services import hostline as HL


@pytest.fixture(autouse=True)
def _line_on(monkeypatch):
    monkeypatch.setenv("DDFLOW_RESOURCES_SURFACE_LINE", "true")


MARKS = Marks(
    cpu=(60.0, 80.0),
    psi=(10.0, 30.0),
    mem_available=(25.0, 10.0),
    disk=(85.0, 93.0),
    inode=(85.0, 95.0),
    pids=(80.0, 95.0),
    fd=(80.0, 95.0),
)


def _line(r):
    return compact(r, pressure(r, MARKS))


def test_ok_is_one_lean_line_with_every_known_figure():
    r = Resources(
        cpu_pct=41.0, psi_io=3.0, mem_available_pct=62.0, disk_used_pct=71.0, inode_used_pct=12.0
    )
    assert _line(r) == "host: ok cpu 41% io 3% mem 62% free disk 71% (repo) inodes 12%"


def test_busy_leads_with_the_hint_naming_the_signal():
    got = _line(Resources(cpu_pct=65.0, disk_used_pct=50.0))
    assert got.startswith("host: busy (cpu 65% used: defer full test runs")
    assert "disk 50%" in got


def test_overloaded_disk_says_to_clean_up():
    got = _line(Resources(disk_used_pct=94.0))
    assert got.startswith("host: overloaded (disk 94% full: run ddflow cleanup)")


def test_unknown_figures_are_left_out_never_zero():
    got = _line(Resources(cpu_pct=10.0))
    assert got == "host: ok cpu 10%"
    assert "0%" not in got.replace("10%", "")


def test_nothing_known_is_unknown():
    assert _line(Resources()) == "host: unknown"


def test_the_line_is_off_when_the_knob_is_off(tmp_path):
    cfg = Config.load(tmp_path)
    cfg.resources.surface_line = False
    assert HL.host_line(tmp_path, cfg, FakeHostResources(Resources(cpu_pct=1.0))) == ""


def test_an_injected_probe_is_read_once_per_call(tmp_path):
    cfg = Config.load(tmp_path)
    probe = FakeHostResources(Resources(cpu_pct=12.0))
    assert HL.host_line(tmp_path, cfg, probe).startswith("host: ok cpu 12%")
    assert probe.calls == 1


def test_the_default_probe_is_cached_for_one_command(tmp_path, monkeypatch):
    cfg = Config.load(tmp_path)
    reads = []

    class Counting:
        timeout_s = 5.0

        def read(self):
            reads.append(1)
            return Resources(cpu_pct=5.0)

    monkeypatch.setattr(HL.hostprobe, "default_probe", lambda repo, wt: Counting())
    HL._cache.clear()
    a = HL.host_line(tmp_path, cfg)
    b = HL.host_line(tmp_path, cfg)
    assert a == b and len(reads) == 1


def _patch_probe(monkeypatch, reading):
    probe = FakeHostResources(reading)
    monkeypatch.setattr(HL.hostprobe, "default_probe", lambda repo, wt: probe)
    HL._cache.clear()
    return probe


def _cli(repo, capsys, *argv):
    from ddflow.surfaces.cli import main

    capsys.readouterr()
    code = main(["--repo", str(repo), *argv])
    return code, capsys.readouterr().out


def test_status_carries_the_host_line_in_text_and_json(repo, monkeypatch, capsys):
    import json

    _patch_probe(monkeypatch, Resources(cpu_pct=70.0, disk_used_pct=50.0))
    code, out = _cli(repo, capsys, "status")
    assert code == 0 and "host: busy (cpu 70% used" in out
    HL._cache.clear()
    _, out = _cli(repo, capsys, "--json", "status")
    assert json.loads(out)["host"].startswith("host: busy")


def test_the_brief_carries_the_host_line(repo, monkeypatch):
    from ddflow.api import brief

    _patch_probe(monkeypatch, Resources(disk_used_pct=95.0))
    text = brief(repo).data["text"]
    assert "host: overloaded (disk 95% full: run ddflow cleanup)" in text


def test_the_brief_carries_the_ok_line_too(repo, monkeypatch):
    from ddflow.api import brief

    _patch_probe(monkeypatch, Resources(cpu_pct=10.0))
    assert "host: ok cpu 10%" in brief(repo).data["text"]


def test_a_level_driven_by_an_unrendered_figure_is_still_shown():
    got = _line(Resources(pids_used_pct=97.0))
    assert got.startswith("host: overloaded (") and "unknown" not in got


def test_the_cache_is_stamped_after_the_read_and_bounded(tmp_path, monkeypatch):
    cfg = Config.load(tmp_path)
    now = [0.0]

    class Slow:
        timeout_s = 5.0

        def read(self):
            now[0] += 0.9  # a slow read must not age the reading before it is stored
            return Resources(cpu_pct=5.0)

    monkeypatch.setattr(HL.hostprobe, "default_probe", lambda repo, wt: Slow())
    HL._cache.clear()
    HL.host_line(tmp_path, cfg, clock=lambda: now[0])
    now[0] += 0.5
    HL.host_line(tmp_path, cfg, clock=lambda: now[0])
    assert now[0] == 1.4  # the second call hit the cache: no second read
    for i in range(HL._CACHE_MAX + 3):
        HL.host_line(tmp_path / str(i), cfg, clock=lambda: now[0])
    assert len(HL._cache) <= HL._CACHE_MAX


def test_doctor_notes_are_empty_when_the_knob_is_off(tmp_path):
    cfg = Config.load(tmp_path)
    cfg.resources.surface_line = False
    probe = FakeHostResources(Resources(disk_used_pct=95.0))
    assert HL.doctor_notes(tmp_path, cfg, probe) == [] and probe.calls == 0


def test_next_and_claim_carry_the_line(repo, monkeypatch, capsys):
    import json

    _patch_probe(monkeypatch, Resources(cpu_pct=10.0))
    _cli(repo, capsys, "task", "add", "T1", "--title", "one")
    HL._cache.clear()
    _, out = _cli(repo, capsys, "--json", "next")
    assert json.loads(out)["host"].startswith("host: ok cpu 10%")
    HL._cache.clear()
    _, out = _cli(repo, capsys, "--json", "claim", "T1")
    assert json.loads(out)["host"].startswith("host: ok cpu 10%")


def test_the_plain_text_claim_carries_the_line(repo, monkeypatch, capsys):
    _patch_probe(monkeypatch, Resources(cpu_pct=10.0))
    _cli(repo, capsys, "task", "add", "T1", "--title", "one")
    HL._cache.clear()
    _, out = _cli(repo, capsys, "claim", "T1")
    assert "host: ok cpu 10%" in out


def test_lanes_text_ends_with_the_line(repo, monkeypatch, capsys):
    _patch_probe(monkeypatch, Resources(cpu_pct=10.0))
    _cli(repo, capsys, "task", "add", "T1", "--title", "one")
    _cli(repo, capsys, "claim", "T1")
    HL._cache.clear()
    _, out = _cli(repo, capsys, "lanes")
    assert out.rstrip().endswith("host: ok cpu 10%")


def test_the_line_stays_off_every_surface_when_the_knob_is_off(repo, monkeypatch, capsys):
    import json

    _patch_probe(monkeypatch, Resources(cpu_pct=10.0))
    monkeypatch.setenv("DDFLOW_RESOURCES_SURFACE_LINE", "false")
    HL._cache.clear()
    _, out = _cli(repo, capsys, "--json", "status")
    assert "host" not in json.loads(out)


def test_doctor_notes_the_level_and_the_unavailable_figures(tmp_path):
    cfg = Config.load(tmp_path)
    r = Resources(disk_used_pct=95.0, reasons={"cpu_pct": "no getloadavg"})
    notes = HL.doctor_notes(tmp_path, cfg, FakeHostResources(r))
    assert notes[0].startswith("host: overloaded")
    assert any("cpu_pct (no getloadavg)" in n for n in notes)
    healthy = Resources(
        cpu_pct=10.0,
        cpu_cores=4.0,
        psi_cpu=0.0,
        psi_io=0.0,
        psi_mem=0.0,
        mem_available_pct=90.0,
        disk_used_pct=10.0,
        inode_used_pct=10.0,
        pids_used_pct=5.0,
        fd_used_pct=5.0,
    )
    assert HL.doctor_notes(tmp_path, cfg, FakeHostResources(healthy)) == []


def test_ci_gate_evidence_carries_the_line(tmp_path, monkeypatch):
    from ddflow.services.gates import runner as GR

    cfg = Config.load(tmp_path)
    _patch_probe(monkeypatch, Resources(cpu_pct=10.0))

    class P:
        code = 0
        elapsed_s = 1.0
        waited_s = 0.0
        cpu_user_s = None
        cpu_sys_s = None
        maxrss_kb = None
        resources_source = "unavailable"

    class G:
        id = "ci"
        command = "true"

    ev = GR._run_evidence(G(), tmp_path, P(), "", "true", None, None, cfg)
    assert ev["host"].startswith("host: ok cpu 10%")
