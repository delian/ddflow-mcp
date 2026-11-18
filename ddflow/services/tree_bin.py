"""A `ddflow` that runs THIS worktree's code (DX-worktree-bin-on-path).

The `ddflow` on PATH resolves to the primary checkout's venv, so a manual check inside a
claimed worktree of ddflow itself exercised main's code, not the branch's. A claim of a
tree holding a ddflow source package writes a shim at `<tree>/.ddflow/local/bin/ddflow`
(git-ignored with the rest of `local/`) that puts the tree first on `sys.path` and runs its
code, leaving the caller's directory where it was; running it, or putting its directory
first on PATH, makes the branch's code the one that runs. The installed command is
untouched. The shim must NOT export `PYTHONPATH`: pinning the tree there reached the gate
process and every child, so a ci gate's baseline measurement on the base declined the
inherited branch checkout as an environment leak and recorded the gate unavailable
(Bce40f8487c).
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

from ddflow.adapters.env import PATH_SEP

from ..adapters.env import DEFAULT as ENV
from ..infra import fsio
from ..infra import paths as PA

SHIM_REL = Path(".ddflow") / "local" / "bin" / "ddflow"


def is_source_tree(tree: Path) -> bool:
    return (Path(tree) / "ddflow" / "__init__.py").is_file()


def write_shim(tree: Path) -> Path | None:
    """Write (or refresh) the tree's shim; None when `tree` holds no ddflow source."""
    tree = Path(tree).resolve()
    if not is_source_tree(tree):
        return None
    shim = tree / SHIM_REL
    # `-P` keeps safe path: `python -c` must NOT prepend the caller's cwd (a stray `yaml.py`
    # there would shadow a dependency), so `sys.path.insert(0, tree)` alone puts the tree's
    # code first, then `runpy` runs `ddflow` without `-c` taking over argv[0] (alter_sys
    # restores the `-m`-equivalent argv[0] and `__main__`, review finding #1). The caller's
    # cwd is untouched and PYTHONPATH is never written (Bce40f8487c).
    script = (
        "import runpy, sys; sys.path.insert(0, "
        + repr(str(tree))
        + '); runpy.run_module("ddflow", run_name="__main__", alter_sys=True)'
    )
    body = (
        "#!/bin/sh\n# runs the ddflow code of the tree this file lives in\n"
        f'exec {shlex.quote(sys.executable)} -P -c {shlex.quote(script)} "$@"\n'
    )
    try:
        if not shim.is_file() or shim.read_text() != body:
            fsio.atomic_write(shim, body, mode=0o755, fsync=False)
    except OSError:
        return None
    return shim


def shim_dir(tree: Path) -> Path | None:
    """This tree's shim directory (its ``ddflow`` runs the tree's own code), or None.

    The shim lives at `<tree>/.ddflow/local/bin/ddflow`; the DIR is what belongs first on
    ``PATH``, so a nested ``ddflow`` (a gate or ci command that runs ``ddflow ...``) resolves
    to the tree's code rather than the primary checkout's.
    """
    shim = Path(tree).resolve() / SHIM_REL
    return shim.parent if shim.is_file() else None


def with_shim_on_path(env, tree: Path) -> dict[str, str]:
    """`env` with `shim_dir(tree)` first on ``PATH``; the same dict when the tree has no shim.

    The shim only shadows the ``ddflow`` NAME -- its directory holds nothing else -- so
    ``git``, ``pytest`` and every other command a gate runs still resolve exactly as before.
    A dict with no ``PATH`` falls back to this process's, so a runner that applies the
    returned dict over its own environment never replaces the inherited path with the shim
    directory alone.
    """
    directory = shim_dir(tree)
    if directory is None:
        return env
    env = dict(env)
    path = env.get("PATH")
    if path is None:
        path = ENV.get("PATH", "")
    env["PATH"] = str(directory) + (PATH_SEP + path if path else "")
    return env


def advice(tree: Path) -> str:
    """The claim line naming the shim (or the PYTHONPATH fallback when it cannot be written);
    "" when the tree holds no ddflow source."""
    shim = write_shim(tree)
    if shim is None:
        if not is_source_tree(tree):
            return ""
        return f"could not write a ddflow shim; for this tree's code: export PYTHONPATH={shlex.quote(str(Path(tree).resolve()))}"
    return (
        f"ddflow from this tree's code: {shim}  "
        f"(or: export PATH={shlex.quote(str(shim.parent))}:$PATH). "
        "The `ddflow` on PATH runs the primary's code."
    )


def stale_notes(cwd: Path) -> list[str]:
    """A doctor warning when `cwd` is in a ddflow source tree other than the running one."""
    top = _top(Path(cwd))
    if top is None or not is_source_tree(top):
        return []
    running = PA.package_parent()
    if running == top:
        return []
    shim = top / SHIM_REL
    return [
        f"this ddflow runs the code in {running}, not the tree you are in ({top}): a manual "
        f"check here tests the wrong code. Use {shim if shim.is_file() else 'a claim-made shim'}"
        f" or `export PYTHONPATH={shlex.quote(str(top))}`."
    ]


def _top(cwd: Path) -> Path | None:
    for p in (cwd.resolve(), *cwd.resolve().parents):
        if (p / ".git").exists():
            return p
    return None


def with_advice(first: str, wt) -> str:
    """`first` (the claim's advice lines so far) plus the shim line for worktree `wt`."""
    return "\n  ".join(filter(None, (first, advice(Path(wt.path)) if wt else "")))
