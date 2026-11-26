"""An install run from a lane's worktree must not land in the primary checkout's shared `.venv`
(B1e537cfe24; earlier B4e7af0f14f, B682472298e, B585df26eb1).

The shared `.venv` holds the editable install every agent's `ddflow` resolves. Inside a linked
worktree, `uv pip install -e .` (uv reads `VIRTUAL_ENV` first, and walks up to the primary's
`.venv` when the tree has none), `pip install -e .` / `python -m pip ...` with the activated
interpreter, and `uv run --active` / `uv sync --active` write THAT install, repointing it at the
lane's tree: the primary's `ddflow` then imports another lane's code and refuses every call.
`isolate_venv` and the gate env scrub cover ddflow's own children; an agent's own shell command
is refused here by the command hook, naming the worktree's own environment instead.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import forbidden as FB


def _git(cwd: Path, *args: str) -> None:
    """git with the machine's own configuration out of the way (no signing, no global hooks)."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        env=env,
    )


@pytest.fixture
def trees(tmp_path: Path) -> tuple[Path, Path]:
    """A primary checkout with a shared `.venv` and a linked worktree under it."""
    primary = tmp_path / "proj"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")
    _git(primary, "config", "user.email", "t@example.com")
    _git(primary, "config", "user.name", "T")
    (primary / "README.md").write_text("x\n")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-qm", "x")
    (primary / ".venv").mkdir()
    (primary / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    wt = primary / ".ddflow" / "worktrees" / "T1"
    _git(primary, "worktree", "add", "-q", "-b", "T1", str(wt))
    return primary, wt


def _check(cmd: str, cwd: Path, env: dict[str, str] | None = None):
    return FB.check(cmd, Config(), cwd=cwd, env=env if env is not None else {})


REFUSED = [
    "uv pip install -e .",
    "uv pip install --editable .",
    "uv pip install .",
    "uv pip sync requirements.txt",
    "uv pip uninstall ddflow-mcp",
    "pip install -e .",
    "pip3 install -e .",
    "python -m pip install -e .",
    "python3 -m pip install .",
    "VIRTUAL_ENV=/elsewhere/.venv uv pip install -e .",
    "uv run --active pytest tests/test_x.py",
    "uv sync --active",
    "cd sub && uv pip install -e ..",
    "uv -q pip install -e .",
    "uv --offline pip install -e .",
    "uv --directory . pip install -e .",
    "uv -q run --active pytest tests/test_x.py",
    "python -X utf8 -m pip install -e .",
    "python -W ignore -m pip install -e .",
    "python3 -mpip install -e .",
    "python -m pip -q install -e .",
    "python -m pip --disable-pip-version-check install -e .",
    "pip --log /tmp/l install -e .",
    "uv pip install --python python3 -e .",
    "uv pip install --python 3.12 -e .",
]


@pytest.mark.parametrize("cmd", REFUSED)
def test_an_install_from_a_worktree_into_the_shared_venv_is_refused(trees, cmd):
    primary, wt = trees
    r = _check(cmd, wt, {"VIRTUAL_ENV": str(primary / ".venv")})
    assert r is not None, cmd
    assert "shared" in r.message() and ".venv" in r.message(), r.message()


def test_the_shared_venv_path_spelled_out_is_refused(trees):
    primary, wt = trees
    assert _check(f"{primary}/.venv/bin/pip install -e .", wt) is not None
    assert _check(f"{primary}/.venv/bin/python -m pip install -e .", wt) is not None


ALLOWED = [
    "uv run pytest tests/test_x.py",
    "uv sync",
    "uv run --with pytest-xdist pytest -n 4 tests/test_x.py",
    "uv pip install --python .venv -e .",
    "uv pip install -p .venv/bin/python -e .",
    "uv pip install --target build/vendor .",
    ".venv/bin/pip install -e .",
    "./.venv/bin/python -m pip install -e .",
    "uv pip list",
    "pip list",
    "pip show ddflow-mcp",
    "uv pip install --system requests",
    "uv pip install -t/vendor pkg",
    "uv -q pip list",
    "python -c 'import pip'",
]


@pytest.mark.parametrize("cmd", ALLOWED)
def test_the_worktrees_own_environment_or_a_read_is_allowed(trees, cmd):
    primary, wt = trees
    assert _check(cmd, wt, {"VIRTUAL_ENV": str(primary / ".venv")}) is None, cmd


def test_a_venv_activated_inside_the_worktree_is_its_own(trees):
    _primary, wt = trees
    (wt / ".venv").mkdir()
    (wt / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    env = {"VIRTUAL_ENV": str(wt / ".venv")}
    assert _check("uv pip install -e .", wt, env) is None
    assert _check("uv run --active pytest tests/test_x.py", wt, env) is None


def test_with_nothing_activated_uv_pip_finds_the_worktrees_own_venv(trees):
    _primary, wt = trees
    assert _check("uv pip install -e .", wt) is not None  # no own .venv: walks up to the shared one
    (wt / ".venv").mkdir()
    (wt / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    assert _check("uv pip install -e .", wt) is None


def test_the_primary_checkout_itself_is_not_guarded(trees):
    primary, _wt = trees
    assert _check("uv pip install -e .", primary, {"VIRTUAL_ENV": str(primary / ".venv")}) is None


def test_the_lift_lets_it_through(trees):
    primary, wt = trees
    env = {"VIRTUAL_ENV": str(primary / ".venv"), "DDFLOW_HOOKS_ALLOW": "shared-venv"}
    assert _check("uv pip install -e .", wt, env) is None


def test_an_empty_virtual_env_assignment_clears_it(trees):
    primary, wt = trees
    (wt / ".venv").mkdir()
    (wt / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    env = {"VIRTUAL_ENV": str(primary / ".venv")}
    assert _check("VIRTUAL_ENV= uv pip install -e .", wt, env) is None
    assert _check("uv pip install -e .", wt, env) is not None


def test_a_bare_python_dash_m_is_no_install(trees):
    primary, wt = trees
    assert _check("python -m", wt, {"VIRTUAL_ENV": str(primary / ".venv")}) is None
    assert _check("python -X utf8 -m", wt, {}) is None


def test_pips_own_python_option_names_the_target(trees):
    primary, wt = trees
    env = {"VIRTUAL_ENV": str(primary / ".venv")}
    assert _check(f"pip --python {primary}/.venv/bin/python install -e .", wt, env) is not None
    assert _check("pip --python .venv/bin/python install -e .", wt, env) is None
    assert _check("python -m pip --python .venv/bin/python install -e .", wt, env) is None


def test_a_python_version_resolves_to_the_activated_environment(trees):
    primary, wt = trees
    (wt / ".venv").mkdir()
    (wt / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    assert (
        _check("uv pip install --python 3.12 -e .", wt, {"VIRTUAL_ENV": str(wt / ".venv")}) is None
    )
    assert _check("uv pip install --python 3.12 -e .", wt, {"VIRTUAL_ENV": str(primary / ".venv")})


def test_uv_directory_moves_the_discovery(trees):
    primary, wt = trees
    (wt / ".venv").mkdir()
    (wt / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    assert _check("uv pip install -e .", wt) is None
    assert _check(f"uv --directory {primary} pip install -e .", wt) is not None


def test_pip_python_by_bare_name_is_unknown_and_refused(trees):
    _primary, wt = trees
    (wt / ".venv").mkdir()
    (wt / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    env = {"VIRTUAL_ENV": str(wt / ".venv")}
    assert _check("pip --python python3 install -e .", wt, env) is not None


def test_an_unknown_home_in_uv_directory_is_a_verdict_not_a_crash(trees):
    _primary, wt = trees
    # The literal `~nosuchuser-xyz` stays a relative directory under the tree (as bash leaves
    # it); with no .venv there discovery walks up to the shared one: a refusal, not a traceback.
    assert _check("uv --directory ~nosuchuser-xyz/proj pip install -e .", wt) is not None
