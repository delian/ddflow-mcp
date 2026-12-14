"""Installed hooks run the primary checkout's / installed ddflow, never the code of the
directory they happen to run in (bug Bdd1a984d38).

`python -m` puts the working directory ahead of PYTHONPATH, and agent shells export
`PYTHONPATH=:` (the working directory again), so a hook fired in a linked worktree of
ddflow ran the branch's unmerged code against the shared event log. Every test here
stands in a directory holding a `ddflow` package that leaves a marker when imported:
the hook line must not import it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from _cli_helpers import run_cli

from ddflow.api.setup import hooks_plugin as HP
from ddflow.services import enforce as E
from ddflow.services import launchers as LA
from ddflow.services.enforce import hooks as H
from ddflow.services.swarm import lanehooks as LH

ROOT = Path(__file__).resolve().parents[1]
#: What agent shells here export: two empty entries, each meaning the working directory.
CWD_FIRST = ":"


def _poison(tree: Path) -> Path:
    """A `ddflow` package in `tree` whose import leaves a marker; returns the marker."""
    pkg = tree / "ddflow"
    pkg.mkdir(parents=True)
    marker = tree / "branch-code-ran"
    body = f"open({str(marker)!r}, 'w').close()\nprint('BRANCH CODE')\n"
    (pkg / "__init__.py").write_text(body)
    (pkg / "__main__.py").write_text("")
    return marker


@pytest.fixture
def lane(tmp_path: Path) -> tuple[Path, Path]:
    tree = tmp_path / "lane"
    tree.mkdir()
    return tree, _poison(tree)


def _env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONSAFEPATH")}
    return {**env, **extra}


def _sh(line: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", "-c", line], cwd=cwd, env=env, capture_output=True, text=True, timeout=120
    )


def _fake_installed(bindir: Path) -> Path:
    """A console script as an install writes one: no working directory on its path of its
    own, so whatever it imports comes from PYTHONPATH, then the installation."""
    bindir.mkdir(parents=True)
    exe = bindir / "ddflow"
    exe.write_text(
        f"#!{sys.executable}\nimport sys\nsys.path.append({str(ROOT)!r})\n"
        "import ddflow\nprint(ddflow.__file__)\n"
    )
    exe.chmod(0o755)
    return exe


@pytest.mark.parametrize("inherited", [None, CWD_FIRST], ids=["no-pythonpath", "cwd-pythonpath"])
def test_the_source_checkout_line_ignores_the_working_directory(lane, inherited):
    tree, marker = lane
    env = _env() if inherited is None else _env(PYTHONPATH=inherited)
    done = _sh(E.command_line("--version"), tree, env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not marker.exists(), "the hook ran the code of the tree it stood in"
    assert done.stdout.startswith("ddflow ")


@pytest.mark.parametrize("which", ["source-line", "lane-argv", "script-line"])
def test_no_launcher_runs_a_sitecustomize_from_the_working_directory(
    lane, tmp_path, monkeypatch, which
):
    """Python imports `sitecustomize` from any path entry at startup, so an inherited
    `PYTHONPATH=:` behind the package's parent still ran the branch's files."""
    tree, _ = lane
    marker = tree / "sitecustomize-ran"
    (tree / "sitecustomize.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    env = _env(PYTHONPATH=CWD_FIRST)
    if which == "lane-argv":
        argv = LH.check_argv(tmp_path, "lane-x")
        subprocess.run(argv, cwd=tree, env=env, input="{}", text=True, timeout=120, check=True)
    else:
        if which == "script-line":
            exe = _fake_installed(tmp_path / "bin")
            monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ['PATH']}")
            monkeypatch.setattr(H, "_running_from_source", lambda: False)
        done = _sh(E.command_line("--version"), tree, env)
        assert done.returncode == 0, done.stdout + done.stderr
        # the branch under test ran: the fake script prints a path, ddflow a version
        assert done.stdout.strip().endswith("__init__.py") == (which == "script-line")
    assert not marker.exists()


@pytest.mark.parametrize("exec_", [False, True], ids=["plain", "exec"])
def test_the_installed_script_line_ignores_a_cwd_pythonpath(lane, tmp_path, monkeypatch, exec_):
    tree, marker = lane
    exe = _fake_installed(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(H, "_running_from_source", lambda: False)
    line = E.command_line("--version", exec_=exec_)
    assert str(exe) in line and "-m ddflow" not in line
    done = _sh(line, tree, _env(PYTHONPATH=CWD_FIRST))
    assert done.returncode == 0, done.stdout + done.stderr
    assert not marker.exists(), done.stdout


def test_the_path_fallback_ignores_a_cwd_pythonpath(lane, tmp_path, monkeypatch):
    tree, marker = lane
    monkeypatch.setattr(H, "launch_python", lambda: str(tmp_path / "gone" / "python3"))
    exe = _fake_installed(tmp_path / "bin")
    env = _env(PYTHONPATH=CWD_FIRST, PATH=f"{exe.parent}{os.pathsep}{os.environ['PATH']}")
    done = _sh(E.command_line("--version"), tree, env)
    assert done.returncode == 0, done.stdout + done.stderr
    # the fake console script's own output: the fallback is what ran
    assert done.stdout.strip().endswith("__init__.py"), done.stdout
    assert not marker.exists(), done.stdout


def _exe(bindir: Path, text: str) -> Path:
    bindir.mkdir(parents=True)
    exe = bindir / "ddflow"
    exe.write_text(text)
    exe.chmod(0o755)
    return exe


def _as_installed(monkeypatch, exe: Path) -> None:
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(H, "_running_from_source", lambda: False)


@pytest.mark.parametrize("name", ["vendor", "lib/site-packages", "v $(touch pwned) $HOME"])
def test_a_script_that_needs_its_package_named_gets_it(lane, tmp_path, monkeypatch, name):
    """`pip install --target`: the console script finds the package only by PYTHONPATH,
    whatever the directory is called, so the line names it (quoted) and nothing inherited."""
    tree, marker = lane
    vendor = tmp_path / name
    (vendor / "ddflow").mkdir(parents=True)
    (vendor / "ddflow" / "__init__.py").write_text("")
    exe = _exe(
        tmp_path / "bin",
        f"#!{sys.executable}\nimport sys\nimport ddflow\nprint(ddflow.__file__)\n"
        f"sys.exit(0 if ddflow.__file__.startswith({str(vendor)!r}) else 1)\n",
    )
    _as_installed(monkeypatch, exe)
    monkeypatch.setenv("DDFLOW_LAUNCH_ROOT", str(vendor))
    done = _sh(E.command_line("--version"), tree, _env(PYTHONPATH=CWD_FIRST))
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.strip() == str(vendor / "ddflow" / "__init__.py")
    assert not marker.exists() and not (tree / "pwned").exists()


def _root_dependent(tmp_path, monkeypatch, name: str) -> Path:
    """An "installed" script that works only while the package root `name` is named to it."""
    vendor = tmp_path / name
    (vendor / "ddflow").mkdir(parents=True)
    (vendor / "ddflow" / "__init__.py").write_text("")
    exe = _exe(tmp_path / "bin", '#!/bin/sh\n[ -n "$PYTHONPATH" ] && echo script\n')
    _as_installed(monkeypatch, exe)
    monkeypatch.setenv("DDFLOW_LAUNCH_ROOT", str(vendor))
    return vendor


ROOT_NAMES = ["vendor", "v $(touch pwned) $HOME `x`"]


@pytest.mark.parametrize("name", ROOT_NAMES)
def test_a_removed_package_root_falls_back_to_path(tmp_path, monkeypatch, name):
    """The script is still there but the root it needs is gone: the line must take the
    PATH fallback, not run a script that cannot import, and `doctor` must see it."""
    vendor = _root_dependent(tmp_path, monkeypatch, name)
    line = E.command_line("hooks check-commit")
    healthy = _exe(tmp_path / "other", "#!/bin/sh\necho fallback\n")
    env = _env(PATH=f"{healthy.parent}{os.pathsep}{os.environ['PATH']}")
    assert _sh(line, tmp_path, env).stdout.strip() == "script"
    assert not LA.check_command("x", line, "fix")
    (vendor / "ddflow" / "__init__.py").unlink()
    done = _sh(line, tmp_path, env)
    assert done.stdout.strip() == "fallback", done.stdout + done.stderr
    assert LA.check_command("x", line, "fix")
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("name", ROOT_NAMES)
def test_a_plugin_launcher_with_a_removed_root_reaches_path(tmp_path, monkeypatch, name):
    """The plugin moves on only when a candidate cannot start, so the root-dependent one
    must itself hand over to the `ddflow` on PATH."""
    vendor = _root_dependent(tmp_path, monkeypatch, name)
    monkeypatch.setattr(HP, "which", lambda _n: str(tmp_path / "bin" / "ddflow"))
    monkeypatch.setattr(HP, "running_from_source", lambda: False)
    first = HP.launchers()[0]
    healthy = _exe(tmp_path / "other", "#!/bin/sh\necho fallback $*\n")
    path = f"{healthy.parent}{os.pathsep}{os.environ['PATH']}"

    def run() -> str:
        return subprocess.run(
            [*first["argv"], "stop"],
            cwd=tmp_path,
            env={**_env(PATH=path), **first["env"]},
            capture_output=True,
            text=True,
            timeout=120,
        ).stdout.strip()

    assert run() == "script"
    (vendor / "ddflow" / "__init__.py").unlink()
    assert run() == "fallback hooks run stop"


def test_a_probe_that_could_not_run_names_nothing(tmp_path, monkeypatch):
    """No answer is not "needs its package named": that would put a site-packages directory
    ahead of the standard library on a normal install merely probed on a bad day."""
    exe = _exe(tmp_path / "bin", "#!/nonexistent/python3\n")
    _as_installed(monkeypatch, exe)
    assert f'then PYTHONSAFEPATH=1 PYTHONPATH= "{exe}"' in E.command_line("--version")


def test_a_script_that_finds_its_package_gets_no_pythonpath(tmp_path, monkeypatch):
    """Ahead of the standard library a site-packages directory could shadow it."""
    exe = _fake_installed(tmp_path / "bin")
    _as_installed(monkeypatch, exe)
    assert f'then PYTHONSAFEPATH=1 PYTHONPATH= "{exe}"' in E.command_line("--version")


@pytest.mark.parametrize("launcher", ["line", "path-fallback", "plugin"])
def test_a_dash_m_wrapper_does_not_import_the_working_directory(
    lane, tmp_path, monkeypatch, launcher
):
    """A hand-written `exec python3 -m ddflow` wrapper: `-m` would put the cwd first."""
    tree, marker = lane
    exe = _exe(tmp_path / "bin", f'#!/bin/sh\nexec "{sys.executable}" -m ddflow "$@"\n')
    path = f"{exe.parent}{os.pathsep}{os.environ['PATH']}"
    env = _env(PYTHONPATH=f"{ROOT}{os.pathsep}", PATH=path)
    if launcher == "path-fallback":
        monkeypatch.setattr(H, "launch_python", lambda: str(tmp_path / "gone" / "python3"))
    else:
        _as_installed(monkeypatch, exe)
    if launcher == "plugin":
        monkeypatch.setattr(HP, "which", lambda _name: str(exe))
        monkeypatch.setattr(HP, "running_from_source", lambda: False)
        first = HP.launchers()[0]
        done = subprocess.run(
            [*first["argv"], "--help"],
            cwd=tree,
            env={**env, **first["env"]},
            capture_output=True,
            text=True,
            timeout=120,
        )
    else:
        done = _sh(E.command_line("--version"), tree, env)
    # a launcher that failed before importing anything would leave no marker either
    assert done.returncode == 0 and "ddflow" in done.stdout, done.stdout + done.stderr
    assert not marker.exists(), done.stdout + done.stderr


def test_an_installed_script_line_is_not_called_a_redirected_one(tmp_path, monkeypatch):
    exe = _fake_installed(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(H, "_running_from_source", lambda: False)
    monkeypatch.setattr(H, "redirected_from", lambda: tmp_path / "worktree")
    monkeypatch.delenv("DDFLOW_LAUNCH_ROOT", raising=False)
    assert E.redirect_note(E.command_line("hooks check-commit")) == ""
    monkeypatch.setattr(H, "_running_from_source", lambda: True)
    assert "NOTE:" in E.redirect_note(E.command_line("hooks check-commit"))


def test_a_line_that_names_a_bad_launch_root_is_warned_about(tmp_path, monkeypatch):
    """A script that needs its package named embeds that path: a root holding no ddflow
    gets the warning, as an `-m` line does."""
    _as_installed(monkeypatch, _exe(tmp_path / "bin", "#!/bin/sh\nexit 1\n"))
    monkeypatch.setenv("DDFLOW_LAUNCH_ROOT", str(tmp_path / "nothing"))
    assert "WARNING" in E.redirect_note(E.command_line("hooks check-commit"))


def test_a_commit_in_a_worktree_holding_ddflow_source_does_not_run_it(repo, tmp_path):
    """End to end: the installed git hooks, a linked worktree, a real commit. The commit
    is made under a block policy with no lease, so only a hook that really ran ddflow can
    refuse it (the positive control)."""

    def git(cwd: Path, *args: str, check: bool = True, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            env=_env(PYTHONPATH=CWD_FIRST, **env),
            capture_output=True,
            text=True,
            timeout=120,
            check=check,
        )

    assert run_cli(repo, "init")[0] == 0

    (repo / "a.txt").write_text("a\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "seed")
    E.install(repo)
    tree = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(tree), "-b", "lane")
    marker = _poison(tree)
    (tree / "b.txt").write_text("b\n")
    git(tree, "add", "b.txt")
    block = {"DDFLOW_ENFORCE_COMMIT_WITHOUT_LEASE": "block", "DDFLOW_AGENT": "nobody"}
    done = git(tree, "commit", "-q", "-m", "work", check=False, **block)
    assert not marker.exists(), "the installed git hook ran the worktree's unmerged code"
    assert done.returncode != 0 and "lease" in done.stderr, done.stdout + done.stderr


def test_the_harness_plugin_launchers_ignore_the_working_directory(lane, tmp_path):
    tree, marker = lane
    exe = _fake_installed(tmp_path / "bin")
    for launcher in HP.launchers():
        env = _env(PYTHONPATH=CWD_FIRST, PATH=f"{exe.parent}{os.pathsep}{os.environ['PATH']}")
        done = subprocess.run(
            [*launcher["argv"], "--help"],
            cwd=tree,
            env={**env, **launcher.get("env", {})},
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert not marker.exists(), f"{launcher} ran the code of the tree it stood in"


def test_the_lane_hook_argv_ignores_the_working_directory(lane, tmp_path):
    tree, marker = lane
    argv = LH.check_argv(tmp_path, "lane-x")
    assert argv[0] != "env", "a harness runs this argv directly, `env` or not"
    done = subprocess.run(
        argv,
        cwd=tree,
        env=_env(PYTHONPATH=CWD_FIRST),
        input="{}",
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert not marker.exists(), done.stdout + done.stderr
    assert done.returncode == 0, done.stdout + done.stderr
