"""A command whose working directory is gone (Beb9859882a): a lane's shell in a worktree that was
cleaned up. Half the commands ask for the current directory somewhere, so it is settled once, before
any of them runs: with the project named by a full path the process moves there, without one the
command is refused in one line.

Ports and adapters: the directory is read through `infra.paths.calling_dir` and changed through the
`Fs` port; the shell's own `PWD`,
which still names the deleted directory, through `adapters.env`."""

from __future__ import annotations

import shlex
from pathlib import Path

from ..adapters import fs as FS
from ..adapters.env import DEFAULT as ENV
from ..infra.paths import calling_dir, checkout_root


def gone() -> bool:
    return calling_dir() is None


def leave(project: str, fs: FS.Fs = FS.DEFAULT) -> str:
    """Move the process out of a deleted directory into ``project``, the one named by `--repo` or
    DDFLOW_REPO ("" for none); why the command cannot run when that is not possible, else ""."""
    if project and Path(project).is_absolute():
        try:
            fs.chdir(project)
            return ""
        except OSError as exc:  # gone too, or not ours to enter
            return f"cannot work in {project}: {exc.strerror}, and the current directory is deleted"
    root = _project()
    return (
        "the directory this command was started in no longer exists (a finished worktree is "
        f"removed by `ddflow cleanup`). Go to the project (`cd {root}`), or name it by its "
        f"full path: `ddflow --repo {root} ...`, or DDFLOW_REPO"
    )


def _project() -> str:
    """The checkout the deleted directory was in, as far as the shell's `PWD` tells, as a shell
    reads it."""
    here = Path(ENV.get("PWD") or "")
    if not here.is_absolute():
        return "<project>"
    root = checkout_root(next((p for p in here.parents if p.is_dir()), here))
    return shlex.quote(str(root)) if root else "<project>"
