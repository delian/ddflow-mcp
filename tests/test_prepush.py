"""`scripts/ci/pre-push` — the pre-push checks run in a scratch worktree of the pushed commit.

The bug that motivated it (B431fff0197): installed with `pre-commit install`, the checks ran
in the operator's own checkout, and pre-commit fails a hook whenever ANYTHING in the tree
changes while it runs. ddflow agents append to the committed `.ddflow/events/*.jsonl` all
the time, so the minute-long test hook failed -- "files were modified by this hook" -- with
every test green, and the push was refused.

Here the "agent" is deterministic: the hook itself appends to a tracked log in the checkout
the push starts from, which is exactly what a concurrent writer looks like to pre-commit.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "scripts" / "ci" / "pre-push"

pytestmark = pytest.mark.skipif(
    not (shutil.which("pre-commit") and shutil.which("git") and shutil.which("bash")),
    reason="needs pre-commit, git and bash",
)

# One pre-push hook that, while it runs, writes to the ORIGIN checkout the way an agent
# appending to its event log does. `fail_marker` makes it fail on purpose.
_CONFIG = """\
default_stages: [pre-push, manual]
repos:
  - repo: local
    hooks:
      - id: agent-writes-meanwhile
        name: an agent appends to its event log while this runs
        entry: sh -c 'echo "{}" >> "$ORIGIN/events.jsonl"; test ! -e fail_marker'
        language: system
        always_run: true
        pass_filenames: false
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    # Below a folder named as the hook names its own run folder: that is where pytest's basetemp
    # is when the suite itself runs inside the hook (B8195c51b7a), so every test here sees it.
    repo = tmp_path / "ddflow-prepush-run.outer" / "origin"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / ".pre-commit-config.yaml").write_text(_CONFIG)
    (repo / "events.jsonl").write_text("")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def _scratch_worktrees(origin: Path) -> list[str]:
    """The worktrees the hook left behind: every one git lists except the checkout itself.
    By path, never by a name searched in the whole listing: the checkout's own path can
    hold the hook's folder name (B8195c51b7a)."""
    listed = _git(origin, "worktree", "list", "--porcelain").splitlines()
    trees = [
        Path(line.split(" ", 1)[1]).resolve() for line in listed if line.startswith("worktree ")
    ]
    assert origin.resolve() in trees, f"the listing was not read: {listed}"  # never vacuously empty
    return [str(t) for t in trees if t != origin.resolve()]


def test_a_leftover_worktree_is_seen_and_the_checkout_itself_is_not(origin):
    """The helper the cleanup assertions rest on, both ways: nothing from the checkout's own
    path (which holds the hook's folder name here), and a real leftover by its path."""
    assert "ddflow-prepush" in str(origin)
    assert _scratch_worktrees(origin) == []
    left = origin.parent / "left-behind"
    _git(origin, "worktree", "add", "--quiet", "--detach", str(left), "HEAD")
    assert _scratch_worktrees(origin) == [str(left.resolve())]


def _push_line(repo: Path) -> str:
    # A new branch: the remote has nothing, and HEAD is a root commit, so --all-files.
    return f"refs/heads/main {_git(repo, 'rev-parse', 'HEAD')} refs/heads/main {'0' * 40}\n"


def _env(origin: Path) -> dict[str, str]:
    return {**os.environ, "ORIGIN": str(origin), "PRE_COMMIT_HOME": str(origin.parent / "pc")}


def test_the_checks_fail_when_run_in_a_tree_someone_else_writes_to(origin):
    """The hazard itself, pinned: pre-commit run in the pushing checkout, as `pre-commit
    install` would, fails a hook that passed because the tree changed under it."""
    r = subprocess.run(
        ["pre-commit", "run", "--hook-stage", "pre-push", "--all-files"],
        cwd=origin,
        env=_env(origin),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 1
    assert "files were modified by this hook" in r.stdout


def test_the_hook_checks_the_pushed_commit_in_a_scratch_worktree(origin):
    r = subprocess.run(
        ["bash", str(HOOK), "origin", "https://example.invalid/repo.git"],
        cwd=origin,
        input=_push_line(origin),
        env=_env(origin),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert "Passed" in r.stdout and "files were modified" not in r.stdout
    # The writer really did write, to the checkout the push came from.
    assert (origin / "events.jsonl").read_text() == "{}\n"
    # And the scratch worktree is gone.
    assert _scratch_worktrees(origin) == []


def test_a_failing_check_refuses_the_push_and_still_cleans_up(origin):
    (origin / "fail_marker").write_text("")
    _git(origin, "add", "fail_marker")
    _git(origin, "commit", "-qm", "a commit whose checks fail")
    r = subprocess.run(
        ["bash", str(HOOK), "origin", "https://example.invalid/repo.git"],
        cwd=origin,
        input=_push_line(origin),
        env=_env(origin),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 1, f"{r.stdout}\n{r.stderr}"
    assert "Failed" in r.stdout
    assert _scratch_worktrees(origin) == []
    # B823d22f7ca: a red run keeps no scratch folder either (the hook's own log is the record)
    assert _left_in_scratch(origin) == []


def _left_in_scratch(origin: Path) -> list[str]:
    area = origin / ".ddflow" / "local" / "tmp" / "prepush"
    return sorted(p.name for p in area.iterdir()) if area.exists() else []


def test_a_push_running_at_the_same_time_keeps_its_own_folder(origin):
    """B823d22f7ca review: the hook removes its OWN run folder, and the shared `prepush` only when empty."""
    root = origin / ".ddflow" / "local" / "tmp" / "prepush"
    other = root / "ddflow-prepush-run.other"
    other.mkdir(parents=True)
    (other / "pytest-of-x").write_text("held by another push")
    _probe_hook(origin)
    assert (other / "pytest-of-x").exists()
    assert sorted(p.name for p in root.iterdir()) == ["ddflow-prepush-run.other"]


def test_a_green_run_removes_the_scratch_folder_too(origin):
    _probe_hook(origin)
    assert _left_in_scratch(origin) == []


# -- B e9782f0bfc: the hook's scratch space is ddflow's project temp root, not /tmp ---------------

_PROBE = """\
default_stages: [pre-push, manual]
repos:
  - repo: local
    hooks:
      - id: where-am-i
        name: record where the hook runs and where its temp data goes
        entry: sh -c 'printf "%s\\n%s\\n%s\\n" "$TMPDIR" "$PYTEST_DEBUG_TEMPROOT" "$PWD" > "$SEEN"'
        language: system
        always_run: true
        pass_filenames: false
"""


def _probe_hook(origin: Path, extra_env: dict[str, str] | None = None) -> tuple[list[str], str]:
    (origin / ".pre-commit-config.yaml").write_text(_PROBE)
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "probe")
    seen = origin.parent / "seen.txt"
    env = {**_env(origin), "SEEN": str(seen), **(extra_env or {})}
    r = subprocess.run(
        ["bash", str(HOOK), "origin", "https://example.invalid/repo.git"],
        cwd=origin,
        input=_push_line(origin),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    return seen.read_text().splitlines(), _git(
        origin, "status", "--porcelain", "--untracked-files=all"
    )


def test_the_hook_leaves_nothing_of_its_own_in_the_system_temp_directory(origin):
    import tempfile

    sys_tmp = Path(tempfile.gettempdir())
    before = {p.name for p in sys_tmp.glob("ddflow-prepush*")}
    _probe_hook(origin, {"TMPDIR": str(sys_tmp)})  # the caller's TMPDIR is the system one
    assert {p.name for p in sys_tmp.glob("ddflow-prepush*")} == before


def test_the_scratch_worktree_and_temp_dirs_are_under_the_project_temp_root(origin):
    tmpdir, pytest_root, cwd = _probe_hook(origin)[0]
    root = (origin / ".ddflow" / "local" / "tmp" / "prepush").resolve()
    assert (
        Path(tmpdir).resolve().parent == root
        and Path(pytest_root).resolve() == Path(tmpdir).resolve()
    )
    assert Path(tmpdir).name.startswith("ddflow-prepush-run.")  # this run's own folder
    assert Path(cwd).resolve().parent == root and Path(cwd).name.startswith("ddflow-prepush.")
    # and its place and name are what ddflow's foreign-launch guard knows as its own scratch tree
    from ddflow.services import install_info as II

    assert II._in_project_tmp(Path(cwd).resolve()) and Path(cwd).name.startswith(
        II.SCRATCH_PREFIXES
    )


def test_the_scratch_area_never_shows_in_the_checkout_and_is_private(origin):
    (_lines, status) = _probe_hook(origin)
    # the pushing checkout does not see the scratch area (ddflow's own shard writes are not ours)
    assert ".ddflow/local/tmp" not in status and "prepush" not in status
    tmp = origin / ".ddflow" / "local" / "tmp"
    assert tmp.is_dir() and (tmp.stat().st_mode & 0o077) == 0
    assert _scratch_worktrees(origin) == []


def test_an_explicit_tmp_root_in_the_config_is_honoured(origin):
    (origin / ".ddflow").mkdir()
    (origin / ".ddflow" / "config.toml").write_text('[tmp]\nroot = "scratch-here"\n')
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "config")
    tmpdir = _probe_hook(origin)[0][0]
    assert Path(tmpdir).resolve().parent == (origin / "scratch-here" / "prepush").resolve()


# the one fixed system path in scripts/ci is the compatibility matrix's NEUTRAL build directory,
# fixed on purpose so a committed fixture names neither the machine nor the person (its docstring)
_SYSTEM_TMP_BY_DESIGN = {"scripts/ci/compat-matrix"}


def test_no_ci_script_or_hook_config_names_the_system_temp_directory():
    files = [*sorted((ROOT / "scripts").rglob("*")), ROOT / ".pre-commit-config.yaml"]
    offenders = []
    for f in files:
        rel = f.relative_to(ROOT).as_posix()
        if rel in _SYSTEM_TMP_BY_DESIGN or not f.is_file() or "__pycache__" in f.parts:
            continue
        for n, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
            code = line.split("#", 1)[0]
            if re.search(r"(?<![\w.])/tmp(?!\w)", code):
                offenders.append(f"{rel}:{n}: {line.strip()}")
    assert not offenders, (
        "temp data goes under the project temp root (D-project-local-tmp-2026-11-23):\n"
        + "\n".join(offenders)
    )


def test_a_real_pytest_run_in_the_hook_puts_its_basetemp_under_the_project_temp_root(origin):
    """The failure that was reported: pytest's basetemp was /tmp/pytest-of-<user>/pytest-N. Here the hook
    runs a real pytest whose test records its tmp_path."""
    import sys

    (origin / "test_probe.py").write_text(
        "import os\n\ndef test_where(tmp_path):\n    open(os.environ['SEEN'], 'w').write(str(tmp_path))\n"
    )
    (origin / ".pre-commit-config.yaml").write_text(
        "default_stages: [pre-push, manual]\nrepos:\n  - repo: local\n    hooks:\n"
        "      - id: pytest-probe\n        name: pytest records its basetemp\n"
        f"        entry: {sys.executable} -m pytest -q -p no:cacheprovider test_probe.py\n"
        "        language: system\n        always_run: true\n        pass_filenames: false\n"
    )
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "pytest probe")
    seen = origin.parent / "seen.txt"
    r = subprocess.run(
        ["bash", str(HOOK), "origin", "https://example.invalid/repo.git"],
        cwd=origin,
        input=_push_line(origin),
        env={**_env(origin), "SEEN": str(seen), "PYTEST_ADDOPTS": ""},
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    root = (origin / ".ddflow" / "local" / "tmp" / "prepush").resolve()
    assert Path(seen.read_text()).resolve().is_relative_to(root)
