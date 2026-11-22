"""RS-host-selfheal: `ddflow doctor` names a hosting arrangement that would not survive a restart.

Facts come from a FAKE `systemctl` / `loginctl` first on PATH and fixture files under an injected
root: the suite never reads or touches the real user manager of the host it runs on.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import doctor_host as DH

_FAKE_SYSTEMCTL = """#!/bin/sh
# usage: systemctl --user <verb> ...  (all other forms are refused: the fake is read-only)
[ "$1" = "--user" ] || exit 2
shift
case "$1" in
  list-units) cat "$FAKE_HOST/units" 2>/dev/null ;;
  show) f="$FAKE_HOST/props.$2"; [ -f "$f" ] && cat "$f" ;;
  is-system-running) cat "$FAKE_HOST/manager" 2>/dev/null; exit 0 ;;
  *) exit 2 ;;
esac
"""
_FAKE_LOGINCTL = """#!/bin/sh
cat "$FAKE_HOST/linger" 2>/dev/null
"""

GOOD = {
    "Restart": "always",
    "RestartUSec": "10s",
    "StartLimitIntervalUSec": "10min",
    "StartLimitBurst": "5",
    "KillMode": "control-group",
}


def _exe(p: Path, text: str) -> None:
    p.write_text(text, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A fake host: returns a function to set its state; `root` is the fixture filesystem."""
    state, root, bindir = tmp_path / "state", tmp_path / "root", tmp_path / "bin"
    for d in (state, bindir, root / "run/systemd/system", root / "var/lib/systemd/linger"):
        d.mkdir(parents=True)
    _exe(bindir / "systemctl", _FAKE_SYSTEMCTL)
    _exe(bindir / "loginctl", _FAKE_LOGINCTL)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_HOST", str(state))
    monkeypatch.setattr(DH.getpass, "getuser", lambda: "lanes")

    class H:
        pass

    h = H()
    h.root, h.state, h.repo = root, state, tmp_path / "repo"
    (h.repo / ".ddflow/local").mkdir(parents=True)

    def setup(units=("claude-rc@proj.service",), props=None, linger="yes", manager="running"):
        (state / "units").write_text(
            "".join(f"{u} loaded active running desc\n" for u in units), encoding="utf-8"
        )
        for u in units:
            body = {**GOOD, **(props or {})}
            (state / f"props.{u}").write_text(
                "".join(f"{k}={v}\n" for k, v in body.items()), encoding="utf-8"
            )
        (state / "linger").write_text(linger + "\n", encoding="utf-8")
        (state / "manager").write_text(manager + "\n", encoding="utf-8")

    h.setup = setup
    return h


def _keys(host, units=("claude-rc@*.service",)):
    return [f.key for f in DH.findings(DH.collect(host.repo, list(units), host.root))]


def test_parse_span_reads_what_systemctl_prints():
    assert DH.parse_span("10s") == 10.0
    assert DH.parse_span("1min 30s") == 90.0
    assert DH.parse_span("10min") == 600.0
    assert DH.parse_span("infinity") == float("inf")
    assert DH.parse_span("0") == 0.0
    assert DH.parse_span("250ms") == 0.25
    assert DH.parse_span("10sec") == 10.0 and DH.parse_span("2hr") == 7200.0
    assert DH.parse_span("3days") == 259200.0 and DH.parse_span("5minutes") == 300.0
    assert (
        DH.parse_span("1week 2h") == 604800.0 + 7200.0 and DH.parse_span("10ms 5usec") == 0.010005
    )
    assert DH.parse_span("") is None and DH.parse_span("soon") is None


def test_a_host_in_order_has_no_findings(host):
    host.setup()
    assert _keys(host) == []


def test_systemd_absent_skips_everything(host, tmp_path):
    host.setup(linger="no")
    (host.root / "var/run").mkdir(parents=True)
    (host.root / "var/run/reboot-required").write_text("", encoding="utf-8")
    import shutil

    shutil.rmtree(host.root / "run/systemd/system")
    assert _keys(host) == []


def test_linger_off_is_named_with_the_command_that_fixes_it(host):
    host.setup(linger="no")
    f = next(f for f in DH.findings(DH.collect(host.repo, ["claude-rc@*.service"], host.root)))
    assert f.key == "host-linger-off" and "enable-linger lanes" in f.next_call
    assert "operator" in f.owner and "claude-rc@proj.service" in f.text


def test_linger_falls_back_to_the_linger_file_when_loginctl_is_silent(host):
    """logind keeps one file per lingering user: no file is Linger=no, a file is Linger=yes."""
    host.setup(linger="")  # the fake loginctl prints nothing
    assert "host-linger-off" in _keys(host)
    (host.root / "var/lib/systemd/linger/lanes").write_text("", encoding="utf-8")
    assert "host-linger-off" not in _keys(host)


def test_a_degraded_user_manager_is_reported(host):
    host.setup(manager="degraded")
    assert _keys(host) == ["host-user-manager-degraded"]


def test_the_restart_start_limit_that_can_never_trip_is_named(host):
    host.setup(
        props={"StartLimitIntervalUSec": "10s", "StartLimitBurst": "5", "RestartUSec": "10s"}
    )
    f = next(f for f in DH.findings(DH.collect(host.repo, ["claude-rc@*.service"], host.root)))
    assert f.key == "host-unit-start-limit-never-trips"
    assert "501" in f.text and "StartLimitIntervalSec=10min" in f.next_call


def test_a_bounded_start_limit_is_quiet(host):
    host.setup(
        props={"StartLimitIntervalUSec": "10min", "StartLimitBurst": "5", "RestartUSec": "10s"}
    )
    assert _keys(host) == []


def test_a_unit_that_does_not_restart_and_a_loose_kill_mode_are_named(host):
    host.setup(props={"Restart": "no", "KillMode": "process"})
    assert set(_keys(host)) == {"host-unit-no-restart", "host-unit-kill-mode"}


def test_the_default_kill_mode_is_not_a_finding(host):
    host.setup(props={"KillMode": "control-group"})
    assert "host-unit-kill-mode" not in _keys(host)


def test_user_manager_checks_need_a_lane_unit_on_the_host(host):
    host.setup(units=(), linger="no", manager="degraded")  # no claude-rc unit: not a lane host
    assert _keys(host) == []


def test_reboot_required_is_named_anywhere_systemd_runs_with_its_packages(host):
    host.setup(units=())
    (host.root / "var/run").mkdir(parents=True)
    (host.root / "var/run/reboot-required").write_text("*** System restart required ***\n")
    (host.root / "var/run/reboot-required.pkgs").write_text("libc6\nsystemd\nlibc6\n")
    f = DH.findings(DH.collect(host.repo, ["claude-rc@*.service"], host.root))[0]
    assert f.key == "host-reboot-required" and "libc6, systemd" in f.text
    assert "ddflow handoff" in f.next_call


def test_a_boot_id_that_changed_since_the_last_session_is_named(host, monkeypatch):
    host.setup()
    (host.repo / ".ddflow/local/boot").write_text("aaaaaaaa-old\n", encoding="utf-8")
    monkeypatch.setattr(DH._boot, "boot_id", lambda: "bbbbbbbb-new")
    f = DH.findings(DH.collect(host.repo, ["claude-rc@*.service"], host.root))[0]
    assert f.key == "host-boot-id-changed" and f.owner == "agent"
    assert "ddflow recover" in f.next_call


def test_the_doctor_never_rewrites_the_boot_marker(host, monkeypatch):
    host.setup()
    marker = host.repo / ".ddflow/local/boot"
    marker.write_text("aaaaaaaa-old\n", encoding="utf-8")
    monkeypatch.setattr(DH._boot, "boot_id", lambda: "bbbbbbbb-new")
    DH.collect(host.repo, ["claude-rc@*.service"], host.root)
    assert marker.read_text(encoding="utf-8") == "aaaaaaaa-old\n"


def test_a_first_sighting_with_no_marker_is_a_baseline_not_a_reboot(host, monkeypatch):
    host.setup()
    monkeypatch.setattr(DH._boot, "boot_id", lambda: "bbbbbbbb-new")
    assert "host-boot-id-changed" not in _keys(host)


def test_every_finding_renders_owner_next_call_and_a_dedupe_key(host):
    host.setup(linger="no")
    note = DH.findings(DH.collect(host.repo, ["claude-rc@*.service"], host.root))[0].render()
    assert "Owner:" in note and "Next:" in note and "[dedupe: host-linger-off]" in note


def test_the_fakes_are_the_only_systemd_the_suite_sees(host):
    assert str(host.state.parent / "bin") in os.environ["PATH"].split(os.pathsep)[0]


def test_doctor_notes_honours_the_knob_and_never_calls_a_host_when_off(host):
    host.setup(linger="no")
    cfg = Config()
    cfg.health.host_checks = False
    assert DH.doctor_notes(host.repo, cfg, host.root) == []
    cfg.health.host_checks = True
    assert any("host-linger-off" in n for n in DH.doctor_notes(host.repo, cfg, host.root))
    cfg.health.host_units = []
    assert not any("linger" in n for n in DH.doctor_notes(host.repo, cfg, host.root))


def test_the_suite_turns_the_host_checks_off_but_the_shipped_default_is_on():
    assert os.environ.get("DDFLOW_HEALTH_HOST_CHECKS") == "false"
    assert Config().health.host_checks is True and Config().health.host_units == [
        "claude-rc@*.service"
    ]


def test_ddflow_doctor_shows_the_host_notes_when_the_checks_are_on(host, repo, monkeypatch):
    """The wiring: `reporting.doctor` carries the notes (and none when the knob is off)."""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from conftest import run_cli

    from ddflow.api import reporting

    assert run_cli(repo, "init")[0] == 0
    host.setup(linger="no")
    monkeypatch.setattr(DH, "systemd_present", lambda root=Path("/"): True)
    monkeypatch.setenv("DDFLOW_HEALTH_HOST_CHECKS", "true")
    notes = reporting.doctor(repo, agent="a1").data["notes"]
    assert any("[dedupe: host-linger-off]" in n for n in notes), notes
    monkeypatch.setenv("DDFLOW_HEALTH_HOST_CHECKS", "false")
    assert not any("host-linger-off" in n for n in reporting.doctor(repo, agent="a1").data["notes"])
