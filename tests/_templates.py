"""A project with ddflow installed, built once per xdist worker and copied per test.

The ONE place a test gets "a project with ddflow in it": `installed_project(dest, *steps)` gives
`dest` a committed git repository after `ddflow init` and `steps` (CLI argument lists). The
template is built the first time a recipe is asked for, in the calling test's environment, and
copied afterwards; the commands a test is ABOUT still run as processes of their own.

A setting a current operator decision needs for installing belongs in `POLICY`, so no test
about something else has to know it. (None does today: agent settings need no consent,
D76f85e03b4.) A test about a policy sets or removes it itself.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from _cli_helpers import run_setup

#: CLI steps every installed project gets after `init`.
POLICY: tuple[list[str], ...] = ()

_BUILT: dict[str, Path] = {}


def new_git_repo(path: Path) -> Path:
    """A git repository with one commit, as the `repo` fixture makes it."""
    path.mkdir(parents=True, exist_ok=True)
    git = ["git", "-C", str(path)]
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    for key, value in (
        ("user.email", "t@example.com"),
        ("user.name", "Test"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run([*git, "config", key, value], check=True)
    (path / "README.md").write_text("# proj\n")
    commit_all(path, "init")
    return path


def commit_all(path: Path, message: str) -> None:
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", message], check=True)


def _key(steps: tuple[list[str], ...]) -> str:
    """The recipe and every environment setting that could change what it builds."""
    # ddflow's settings, and whatever git reads: its variables and where its config lives.
    env = sorted(
        (k, v)
        for k, v in os.environ.items()
        if k in ("PATH", "HOME", "XDG_CONFIG_HOME") or k.startswith(("DDFLOW_", "GIT_"))
    )
    return repr((steps, POLICY, env))


def forget() -> None:
    """Drop every built template (for the helper's own tests)."""
    _BUILT.clear()


def built(*steps: list[str]) -> Path:
    """The template of `steps` built in the current environment."""
    return _BUILT[_key(steps)]


def _build(where: Path, steps: tuple[list[str], ...]) -> None:
    new_git_repo(where)
    run_setup(where, ["init"], *POLICY, *steps)
    commit_all(where, "installed")


def installed_project(dest: Path, *steps: list[str]) -> Path:
    """Make `dest` (absent, or a fresh repository this replaces) a copy of the project built by
    `ddflow init` and `steps`. A path of the template left anywhere in the copy fails."""
    dest = dest.absolute()  # a repointed link must not be read from its own folder
    key = _key(steps)
    template = _BUILT.get(key)
    if template is None or not template.is_dir():
        # Beside the test folders, so pytest removes it with its base temp directory; a new
        # name every time, so a forgotten build is never built over.
        template = Path(tempfile.mkdtemp(prefix="template-", dir=dest.parent.parent))
        try:
            _build(template, steps)
        except BaseException:
            shutil.rmtree(template, ignore_errors=True)
            raise
        _BUILT[key] = template
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(template, dest, symlinks=True)
    for stale in (dest / ".ddflow").glob("index.db*"):
        stale.unlink()  # an index is derived: the copy makes its own
    if (dest / ".git" / "worktrees").is_dir():
        subprocess.run(["git", "-C", str(dest), "worktree", "repair"], check=True)
    _point_at(dest, template)
    return dest


#: History addressed by its content (blobs) or chained by hashes (event shards): a path inside
#: it is a record of where something happened, and rewriting it would corrupt the record.
_HISTORY = ((".ddflow", "blobs"), (".ddflow", "events"), (".git", "objects"))


def _repoint(link: Path, dest: Path, template: Path) -> None:
    """Point a copied link that still reaches into the template at the copy. A link that cannot
    be followed (a loop) reaches nowhere and is left as it is."""
    try:
        if link.resolve().is_relative_to(dest.resolve()):
            return
        original = (template / link.relative_to(dest)).resolve()
    except (OSError, RuntimeError):
        assert str(template) not in os.readlink(link), f"{link.name}: a link into the template"
        return
    if original.is_relative_to(template.resolve()):
        link.unlink()
        link.symlink_to(dest / original.relative_to(template.resolve()))


def _point_at(dest: Path, template: Path) -> None:
    """Rewrite the template's path in the live files of the copy (remote URLs, hooks, config),
    and fail on any left: a copy that reaches back into the template is not the test's own."""
    old, new = str(template).encode(), str(dest).encode()
    for path in dest.rglob("*"):
        inside = path.relative_to(dest).parts[:2]
        if path.is_symlink():  # `copytree` keeps the target: see where the filesystem goes
            _repoint(path, dest, template)
            continue
        if not path.is_file() or inside in _HISTORY:
            continue
        data = path.read_bytes()
        if old not in data:
            continue
        assert b"\0" not in data, f"{path.name}: a template path in a binary file of the copy"
        path.write_bytes(data.replace(old, new))
