"""The lane temp folder exists wherever the temp scope is exported (Bcd287aca05, TMP-root regression).

pytest's `PYTEST_DEBUG_TEMPROOT` points at the lane folder, and pytest makes `pytest-of-<user>`
below it WITHOUT parents: a folder nobody created killed every pytest run of a new lane identity
(pins recipes included), and `pins regenerate --check` called such a recipe STALE.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import pins as PN
from ddflow.services import tmproot as TR

PY = sys.executable


def test_a_scope_for_a_new_lane_makes_its_folder_so_a_child_pytest_can_start(tmp_path, monkeypatch):
    """The failing path itself: a lane identity with no folder runs a pytest."""
    repo = tmp_path / "proj"
    (repo / ".ddflow").mkdir(parents=True)
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_a.py").write_text("def test_a(tmp_path):\n    assert tmp_path.is_dir()\n")
    (suite / "pytest.ini").write_text("[pytest]\n")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    with TR.active(repo, Config(), "brand-new-lane"):
        lane = repo / ".ddflow" / "local" / "tmp" / "brand-new-lane"
        assert lane.is_dir() and oct(lane.stat().st_mode & 0o777) == "0o700"
        assert os.environ["TMPDIR"] == str(lane)
        assert os.environ["TMP"] == str(lane)
        assert os.environ["TEMP"] == str(lane)
        run = subprocess.run(
            [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(suite)],
            capture_output=True, text=True, cwd=str(suite), env=dict(os.environ),
        )  # fmt: skip
    assert run.returncode == 0, run.stdout + run.stderr


def test_making_the_folder_twice_or_at_once_is_fine(tmp_path):
    repo = tmp_path / "proj"
    (repo / ".ddflow").mkdir(parents=True)
    with TR.active(repo, Config(), "me"), TR.active(repo, Config(), "me"):
        pass
    assert (repo / ".ddflow" / "local" / "tmp" / "me").is_dir()


def test_a_folder_that_cannot_be_made_says_so_and_the_command_still_runs(tmp_path, capsys):
    from ddflow.api import tmp_scope as TS

    repo = tmp_path / "proj"
    (repo / ".ddflow" / "local").mkdir(parents=True)
    (repo / ".ddflow" / "local" / "tmp").write_text("a file where the folder should be")
    cfg = Config()
    with pytest.raises(TR.TmpError) as e:
        with TR.active(repo, cfg, "me"):
            pass
    assert "cannot make the temp folder" in str(e.value) and "[tmp].root" in str(e.value)
    with TS._scope(repo, cfg, "me"):  # the scope of a command: warns, never refuses it
        pass
    assert "cannot make the temp folder" in capsys.readouterr().err


# -- a recipe that could not run is not a stale pin ------------------------------------------------


@pytest.fixture
def tree(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    r = tmp_path / "proj"
    r.mkdir()
    subprocess.run(["git", "-C", str(r), "init", "-q", "-b", "main"], check=True)
    return r


def _recipe(name: str, check: str) -> PN.Recipe:
    return PN.Recipe(name, (f"{name}.txt",), (PY, "-c", check), (PY, "-c", "pass"))


@pytest.mark.parametrize("code", [2, 3, 4])
def test_a_check_that_could_not_run_is_unavailable_never_stale(tree, code):
    """pytest exits 2 (interrupted), 3 (internal error) and 4 (usage / a dead basetemp) when it
    could not judge; only exit 1 means the pin differs."""
    rep = PN.regenerate(
        tree,
        Config.load(tree),
        recipes=[_recipe("broken", f"raise SystemExit({code})")],
        check=True,
    )
    (p,) = rep.pins
    assert p.stale is False and p.unavailable and str(code) in p.unavailable


def test_a_check_that_found_a_difference_is_still_stale(tree):
    rep = PN.regenerate(
        tree, Config.load(tree), recipes=[_recipe("differs", "raise SystemExit(1)")], check=True
    )
    (p,) = rep.pins
    assert p.stale is True and not p.unavailable


def test_the_projects_temp_folder_is_outside_the_checkout_family_of_the_guard(tmp_path):
    """A fixture project below `.ddflow/local/tmp` (pytest's `tmp_path` since TMP-root) must not read
    as "a caller inside the checkout": the foreign-launch guard refused every test subprocess that
    ran a lane's tree deliberately (`DDFLOW_LAUNCH_ROOT`) from there."""
    from ddflow.services import install_info as II

    primary = tmp_path / "primary"
    inside = primary / ".ddflow" / "local" / "tmp" / "lane" / "pytest-of-u" / "pytest-1" / "proj"
    inside.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(primary)], check=True)
    assert II.in_checkout_family(primary / "src", primary) is True
    assert II.in_checkout_family(primary / ".ddflow" / "worktrees" / "L1", primary) is True
    assert II.in_checkout_family(inside, primary) is False
