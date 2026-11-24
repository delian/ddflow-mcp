"""No test starts a real roborev daemon (B3476f0e0df, B2d2c474d47; the third report of one defect).

`gate record --reviewed-sha` calls `roborev list --json`, which AUTO-STARTS a daemon in the caller's
`HOME`; the suite's tests ran it in their tmp projects and never stopped it (6 daemons, 40 GB of pinned
pytest directories). The suite now puts a stub `roborev` first on `PATH` in its scratch `HOME`: it
answers `version` and `list --json`, fakes `daemon run` with a pidfile and a sleep, and starts
nothing real; and a guard fails a run that leaves a roborev process carrying the suite's `HOME`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolation as ISO

ALWAYS = True  # the suite's own isolation: no import closure reaches it


def _suite_home() -> Path:
    return Path(os.environ[ISO.HOME_ENV])


def test_the_suites_roborev_is_the_stub_first_on_path():
    exe = shutil.which("roborev")
    assert exe is not None
    assert Path(exe).resolve().is_relative_to(_suite_home().resolve()), exe


def test_the_stub_answers_version_and_an_empty_job_list_and_starts_nothing():
    before = ISO.leaked_roborev(_suite_home(), by_cwd=False)
    v = subprocess.run(["roborev", "version"], capture_output=True, text=True, timeout=20)
    got = subprocess.run(["roborev", "list", "--json"], capture_output=True, text=True, timeout=20)
    assert v.returncode == 0 and "roborev" in v.stdout
    assert got.returncode == 0 and json.loads(got.stdout) == []
    assert (
        ISO.leaked_roborev(_suite_home(), by_cwd=False) == before
    )  # no daemon was auto-started by asking


def test_the_stubs_daemon_writes_the_pidfile_the_isolation_looks_for(tmp_path):
    home = Path(ISO.tempfile.mkdtemp(prefix="rs-", dir=ISO._short_parent()))
    try:
        env = dict(os.environ, HOME=str(home))
        proc = subprocess.Popen(
            ["roborev", "daemon", "run", "--addr", f"unix://{home / 'roborev.sock'}"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )  # fmt: skip
        try:
            deadline = time.monotonic() + 15
            pid = None
            while pid is None and time.monotonic() < deadline:
                for pf in sorted((home / ISO.ROBOREV_RUNTIME).glob("daemon.*.json")):
                    pid = ISO._daemon_pid(pf)
                time.sleep(0.05)
            assert pid is not None and ISO._is_roborev_daemon(pid)
            assert ISO.leaked_roborev(home) == [pid]  # the guard sees it by the HOME it carries
        finally:
            ISO.terminate_suite_daemons(home)
            proc.kill()
            proc.wait()
        assert ISO.leaked_roborev(home) == []
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_a_process_with_another_home_is_not_a_leak_of_this_suite(tmp_path):
    other = tmp_path / "other-home"
    other.mkdir()
    assert ISO.leaked_roborev(other) == []


def test_the_run_fails_when_a_roborev_process_of_the_suite_is_left(monkeypatch):
    """The session-finish guard: a leak turns a green run red and names the pids."""
    monkeypatch.setattr(ISO, "leaked_roborev", lambda home: [4242])
    assert ISO.leak_verdict(Path("/h"), exitstatus=0) == (
        1,
        "a roborev process of the suite is still alive: pids 4242",
    )
    assert ISO.leak_verdict(Path("/h"), exitstatus=1) == (
        1,
        "a roborev process of the suite is still alive: pids 4242",
    )
    monkeypatch.setattr(ISO, "leaked_roborev", lambda home: [])
    assert ISO.leak_verdict(Path("/h"), exitstatus=0) == (0, "")
    assert ISO.leak_verdict(Path("/h"), exitstatus=1) == (1, "")


def test_no_test_starts_a_real_daemon_by_asking_for_the_job_list(tmp_path):
    """The path that leaked: `review_of` (gate record --reviewed-sha) lists jobs through the exe it
    finds on PATH; with the stub there it cannot start a daemon."""
    from ddflow.services import roborev as RR

    repo = tmp_path / "p"
    repo.mkdir()
    before = ISO.leaked_roborev(_suite_home(), by_cwd=False)
    review, note = RR.review_of(repo, "0" * 40)
    assert review is None and note
    assert ISO.leaked_roborev(_suite_home(), by_cwd=False) == before


@pytest.mark.skipif(shutil.which("roborev") is None, reason="no roborev at all")
def test_the_stub_is_not_the_operators_real_binary():
    assert "stub" in subprocess.run(["roborev", "version"], capture_output=True, text=True).stdout


def test_a_daemon_with_another_home_but_in_the_runs_temp_folder_is_a_leak_too(tmp_path):
    """A test that set its own HOME still ran its daemon in a tmp project: found by where it stands."""
    home = Path(ISO.tempfile.mkdtemp(prefix="rc-", dir=ISO._short_parent()))
    cwd = Path(ISO.tempfile.mkdtemp(prefix="cw-"))  # in the run's temp folder
    try:
        proc = subprocess.Popen(
            ["roborev", "daemon", "run"], cwd=cwd, env=dict(os.environ, HOME=str(home)),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )  # fmt: skip
        try:
            deadline = time.monotonic() + 15
            while (
                not list((home / ISO.ROBOREV_RUNTIME).glob("daemon.*.json"))
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            assert ISO.leaked_roborev(_suite_home()) != []  # not by HOME: by the cwd
        finally:
            ISO.terminate_suite_daemons(home)
            proc.kill()
            proc.wait()
    finally:
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(cwd, ignore_errors=True)
