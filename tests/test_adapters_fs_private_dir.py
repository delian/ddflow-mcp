"""`adapters.fs.new_private_dir`: a fresh directory of an exact mode, never a reused one."""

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
