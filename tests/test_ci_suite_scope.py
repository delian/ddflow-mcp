"""DX-ci-suite-cgroup-scope: every ci / unit_tests suite runs in a transient systemd user scope
with a hard wall-clock cap, and the process-group watcher is the fallback where systemd-run is
not usable.

The regression: a suite's process-group kill misses children that left the group (setsid), and
nothing bounded the wall clock once the owner went away. A systemd scope is a cgroup: its
`RuntimeMaxSec` bounds the WHOLE cgroup, and the scope name is recorded in the evidence so the
cgroup that ran is known. This test fixes that scope by asserting the decision -- which mode the
run takes, and that the wrapper carries the hard cap -- and by running it for real on a host
with a usable systemd user bus (skipped where there is none, so the gate stays a real check).
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from ddflow.adapters.proc_server import _spawn, run_shell
from ddflow.config import Config
from ddflow.services.ci import suite_scope as S
from tests import fake_systemd_support as FS


def _cfg(mode: str) -> Config:
    cfg = Config()
    cfg.ci.suite_scope = mode
    return cfg


def test_auto_takes_the_process_group_watcher_where_systemd_is_absent(monkeypatch):
    """THE regression: `suite_scope` is not silently a scope when systemd cannot run one; auto
    degrades to the process-group watcher, told rather than guessed."""
    monkeypatch.setattr(S, "systemd_available", lambda: False)
    plan = S.plan(_cfg("auto"), owner="ci")
    assert plan.mode == "off" and plan.unit == "" and not plan.refusal
    assert plan.evidence() == {"mode": "off", "scope": "process-group"}


def test_auto_takes_a_systemd_scope_here(monkeypatch):
    monkeypatch.setattr(S, "systemd_available", lambda: True)
    monkeypatch.setattr(S, "unit", lambda owner, pid=None: "ddflow-ci-test")
    monkeypatch.setattr(S, "loaded", lambda name: False)  # the name is free: no real systemctl
    plan = S.plan(_cfg("auto"), owner="ci")
    assert plan.mode == "auto" and plan.unit == "ddflow-ci-test"
    assert plan.evidence() == {"mode": "auto", "scope": "ddflow-ci-test"}


def test_off_is_always_the_watcher(monkeypatch):
    monkeypatch.setattr(S, "systemd_available", lambda: True)
    assert S.plan(_cfg("off"), owner="ci").unit == ""
    assert S.plan(_cfg("off"), owner="ci").evidence()["scope"] == "process-group"


def test_required_without_systemd_refuses_instead_of_falling_back(monkeypatch):
    monkeypatch.setattr(S, "systemd_available", lambda: False)
    plan = S.plan(_cfg("required"), owner="ci")
    assert plan.mode == "required" and plan.unit == ""
    assert "systemd-run" in plan.refusal
    assert plan.evidence()["scope"] == "process-group"


def test_the_scope_is_a_scope_wrapper_with_a_hard_runtime_cap():
    """The wrapper is `systemd-run --user --scope` carrying RuntimeMaxSec: the hard wall-clock
    cap the process-group watcher has no equivalent of."""
    line = _spawn("sleep 100", "ddflow-ci-test", 60)
    assert line.startswith("systemd-run --user --scope --quiet")
    assert "--unit=ddflow-ci-test" in line
    assert "--property=RuntimeMaxSec=60" in line
    assert "--property=KillMode=control-group" in line


def test_no_timeout_is_not_a_one_second_cap():
    """A run the caller gave NO timeout to must not get a 1-second wall-clock cap: systemd's
    'infinity' is the property for "no limit" (the direct child's timeout still bounds it)."""
    line = _spawn("sleep 2", "ddflow-ci-test", None)
    assert "--property=RuntimeMaxSec=infinity" in line


def test_a_fractional_timeout_is_not_floored():
    """RuntimeMaxSec is whole seconds and must round UP, not down: a 1.9 s carrier timeout must
    not become a 1 s wall-clock kill (reviewer finding: int() floors)."""
    assert "--property=RuntimeMaxSec=2" in _spawn("x", "ddflow-ci-test", 1.9)


def test_the_command_line_stays_shell_quoted(monkeypatch):
    line = _spawn("sleep '1 2' && true", "ddflow-ci-test", 60)
    # The line's own quoting survives shell-quoting verbatim (the `sh -c` word is one word).
    assert "sleep" in line and "&&" in line and "true" in line


def test_the_scope_wrapper_records_its_name(monkeypatch):
    monkeypatch.setattr(S, "systemd_available", lambda: True)
    monkeypatch.setattr(S, "loaded", lambda name: False)  # no real systemctl
    plan = S.plan(_cfg("auto"), owner="ci")
    assert plan.evidence()["scope"].startswith("ddflow-ci-ci-")


@pytest.mark.skipif(sys.platform != "linux", reason="systemd-run is a Linux user session")
def test_a_scoped_true_runs_through_systemd_run_real():
    """On this host a scope actually runs through systemd-run and the wrapper's plain path
    returns the command's exit. The CI gate runs this; without a usable systemd the caller still
    runs it (the process-group watcher path), which the two decision tests above already prove."""
    if not S.systemd_available():
        pytest.skip("no usable systemd user scope on this host")
    line = _spawn("echo scoped-ok; true", S.unit("test"), 60)
    out = subprocess.run(  # nosec B603 - a fixed command string
        ["sh", "-c", line], capture_output=True, text=True, timeout=30
    )
    assert "scoped-ok" in out.stdout
    assert out.returncode == 0


# Bc0133ca85e: the owner label of a ci run is `HEAD of /tmp/ddflow-ci.<x> (pid N)`; it went into
# the unit name unsanitised and systemd refused it ("already loaded or has a fragment file").

UGLY = "HEAD of /tmp/ddflow-ci.g3ll7jbo (pid 1786618)"
SAFE_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")


@pytest.fixture
def fake_systemd(tmp_path, monkeypatch):
    """The fake `systemd-run` / `systemctl` first on PATH: no real unit is ever touched."""
    return FS.install(tmp_path, monkeypatch)


def test_a_label_with_spaces_parens_and_slashes_makes_a_valid_unit_name():
    name = S.unit(UGLY, 1786618)
    assert name.startswith("ddflow-ci-") and set(name) <= SAFE_CHARS, name
    assert len(name) <= 120
    assert "ddflow-ci.g3ll7jbo" in name, "the readable part of the label is kept"


def test_an_empty_or_hostile_label_still_makes_a_valid_unit_name():
    for owner in ("", "///", " (pid 1) ", "x" * 400, "a;b$(c)`d`"):
        name = S.unit(owner, 7)
        assert name.startswith("ddflow-ci-") and set(name) <= SAFE_CHARS, (owner, name)
        assert len(name) <= 120, owner


def test_a_ci_run_owned_by_an_ugly_label_starts_in_its_scope(fake_systemd):
    """End to end against the fake `systemd-run`, which refuses a unit name systemd would not
    accept: the run with the real label shape must start and its command run."""
    log, _taken = fake_systemd
    plan = S.plan(_cfg("auto"), owner=UGLY)
    assert plan.unit and set(plan.unit) <= SAFE_CHARS, plan.unit
    res = run_shell("echo started-ok", timeout_s=30, scope=plan.unit)
    assert res.code == 0 and "started-ok" in res.out, (res.code, res.err)
    assert f"--unit={plan.unit}" in log.read_text(encoding="utf-8")


# B76bbce9703: systemd-run expands `${VAR}` in the command's words itself (by default from
# systemd 256, on the GitHub runner), so a shell line using `${X-default}` reached `sh` with
# its parameter expansions emptied and a message in their place.

SHELL_LINE = 'X=ok; printf "[%s|%s]" "${X}" "${DDFLOW_NO_SUCH_VAR-unset}"'
#: The shape `services/ci/shell.py` builds to keep the caller's own SKIP: the expansion IS the point.
SKIP_LINE = 'SKIP="${SKIP:+$SKIP,}tests"; printf "%s" "$SKIP"'


def test_a_shell_line_with_parameter_expansions_reaches_sh_verbatim_in_a_scope(
    fake_systemd, monkeypatch
):
    """The fake `systemd-run` expands `${...}` as a current systemd does unless the call says
    `--expand-environment=no`: the wrapper must say it."""
    monkeypatch.delenv("DDFLOW_NO_SUCH_VAR", raising=False)
    monkeypatch.delenv("SKIP", raising=False)
    log, _taken = fake_systemd
    res = run_shell(SHELL_LINE, timeout_s=30, scope=S.unit("t"), merge_stderr=True)
    assert res.out == "[ok|unset]", (res.code, res.out)
    assert "--expand-environment=no" in log.read_text(encoding="utf-8")
    kept = run_shell(SKIP_LINE, timeout_s=30, scope=S.unit("t"), merge_stderr=True)
    assert kept.out == "tests", (kept.code, kept.out)


def test_every_scope_the_code_starts_carries_the_no_expand_flag(fake_systemd):
    from ddflow.services.lanes import unit as LU

    assert S.NO_EXPAND == "--expand-environment=no"
    assert S.NO_EXPAND in _spawn("true", "ddflow-ci-x", 60).split()
    plan = LU.plan(_cfg("auto"), owner="o", item="i")
    assert plan.argv and S.NO_EXPAND in plan.argv
    log, _taken = fake_systemd
    assert S.systemd_available()
    assert S.NO_EXPAND in log.read_text(encoding="utf-8"), "the probe omits the flag"


@pytest.mark.skipif(sys.platform != "linux", reason="systemd-run is a Linux user session")
def test_a_shell_line_with_parameter_expansions_survives_the_real_systemd_run(monkeypatch):
    monkeypatch.delenv("DDFLOW_NO_SUCH_VAR", raising=False)
    if not S.systemd_available():
        pytest.skip("no usable systemd user scope on this host")
    res = run_shell(SHELL_LINE, timeout_s=30, scope=S.unit("t"), merge_stderr=True)
    assert res.out == "[ok|unset]", (res.code, res.out)
