"""`adapters.fs.new_private_dir`: requested access bits, never a reused directory."""

from __future__ import annotations

import os

import pytest

from ddflow.adapters import fs as FS
from ddflow.adapters import proc as P

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX modes and umask are required")


def test_new_private_dir_has_the_exact_mode_under_a_restrictive_umask(tmp_path):
    target = tmp_path / "private"
    before = os.umask(0o400)
    try:
        FS.new_private_dir(target, 0o700)
    finally:
        os.umask(before)
    assert target.stat().st_mode & 0o777 == 0o700


def test_new_private_dir_never_reuses_an_existing_path(tmp_path):
    target = tmp_path / "taken"
    target.mkdir()
    with pytest.raises(FileExistsError):
        FS.new_private_dir(str(target), 0o700)


def test_the_fallback_branch_also_refuses_an_existing_path_and_names_it(tmp_path, monkeypatch):
    """Without an execute-only open the child's mkdir refuses with the same FileExistsError."""
    for option in ("O_PATH", "O_EXEC", "O_SEARCH"):
        monkeypatch.delattr(os, option, raising=False)
    calls = []
    real_run = P.run
    monkeypatch.setattr(P, "run", lambda *a, **k: calls.append(1) or real_run(*a, **k))
    target = tmp_path / "taken"
    target.mkdir()
    (target / "keep").write_text("peer data\n")
    with pytest.raises(FileExistsError):
        FS.new_private_dir(target, 0o700)
    assert calls, "the isolated-child fallback was not exercised"
    assert (target / "keep").read_text() == "peer data\n"


def test_the_fallback_reports_a_missing_parent_as_it_is_not_as_an_existing_path(
    tmp_path, monkeypatch
):
    """A path that merely contains the word FileExistsError is not an existing path."""
    for option in ("O_PATH", "O_EXEC", "O_SEARCH"):
        monkeypatch.delattr(os, option, raising=False)
    with pytest.raises(OSError) as caught:
        FS.new_private_dir(tmp_path / "FileExistsError" / "capture", 0o700)
    assert not isinstance(caught.value, FileExistsError)


def test_the_fallback_accepts_an_inherited_setgid_bit(tmp_path, monkeypatch):
    """B32afc98ea2: an inherited group bit must not hide owner-readable mode 0700."""
    for option in ("O_PATH", "O_EXEC", "O_SEARCH"):
        monkeypatch.delattr(os, option, raising=False)
    parent = tmp_path / "group-shared"
    parent.mkdir()
    parent.chmod(0o2700)
    target = parent / "capture"
    FS.new_private_dir(target, 0o700)
    assert target.stat().st_mode & 0o2000, "the fixture did not inherit setgid"
    assert target.stat().st_mode & 0o777 == 0o700


def test_the_fallback_ignores_startup_noise_and_reads_the_identity_line(tmp_path, monkeypatch):
    """B32afc98ea2: startup output is isolated and only the final stdout line is identity data."""
    for option in ("O_PATH", "O_EXEC", "O_SEARCH"):
        monkeypatch.delattr(os, option, raising=False)
    startup = tmp_path / "startup"
    startup.mkdir()
    startup_ran = tmp_path / "startup-ran"
    (startup / "sitecustomize.py").write_text(
        f"from pathlib import Path\nPath({str(startup_ran)!r}).touch()\nprint('STARTUP BANNER')\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(startup))
    real_run = P.run

    def add_output(*args, **kwargs):
        made = real_run(*args, **kwargs)
        made.stdout = "EXTRA STDOUT\n" + made.stdout
        return made

    monkeypatch.setattr(P, "run", add_output)
    target = tmp_path / "capture"
    FS.new_private_dir(target, 0o700)
    assert not startup_ran.exists(), "the isolated child executed PYTHONPATH startup code"
    assert target.stat().st_mode & 0o777 == 0o700
