"""`adapters.fs.new_private_dir`: a fresh directory of an exact mode, never a reused one."""

from __future__ import annotations

import os

import pytest

from ddflow.adapters import fs as FS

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
    with pytest.raises(
        OSError
    ):  # FileExistsError natively; a plain OSError from the isolated child
        FS.new_private_dir(str(target), 0o700)
