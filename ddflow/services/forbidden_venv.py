"""An install run from a linked worktree must land in THAT tree's environment, never in the primary
checkout's shared `.venv` (B1e537cfe24; earlier B4e7af0f14f, B682472298e, B585df26eb1).

The shared `.venv` holds the editable install every agent's `ddflow` (and every console script of
the project) resolves. From a lane's worktree these commands write it instead of the tree's own:

* `uv pip install|sync|uninstall` -- uv takes `VIRTUAL_ENV` first, and with nothing activated
  walks up from the cwd to the nearest `.venv`, the primary's when the tree has none;
* `pip install|uninstall`, `python -m pip ...` -- the interpreter on PATH is the activated one;
* `uv run|sync|add|remove --active` -- the activated environment instead of the project's.

Any of them repoints the shared install at the lane's tree: the primary's `ddflow` then imports
another lane's code (and refuses every call), and dangles once the tree is removed. ddflow's own
children are already covered (`isolate_venv` gives a tree its `.venv`, the gate env drops
`VIRTUAL_ENV`); this is the agent's own shell command, refused by the command hook.

Allowed: the tree's own environment named (`--python .venv`, `.venv/bin/pip`, a `VIRTUAL_ENV`
inside the tree), an install that is no environment (`--target`, `--prefix`, `--system`), a read
(`pip list`, `uv pip show`), plain `uv run`/`uv sync` (the project's own `.venv`), and anything in
the primary checkout itself. Lifted with `DDFLOW_HOOKS_ALLOW=shared-venv`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from ..adapters import git
from .forbidden_discard import Refusal, _head

#: The lift name (`DDFLOW_HOOKS_ALLOW=shared-venv`).
LIFT = "shared-venv"
ENTRY = "install into the shared .venv"

_PYTHON = re.compile(r"python[0-9.]*$")
_PIP = re.compile(r"pip[0-9.]*$")
#: `uv pip` / `pip` subcommands that write an environment.
_UV_PIP_WRITES = frozenset({"install", "sync", "uninstall"})
_PIP_WRITES = frozenset({"install", "uninstall"})
#: `uv` project commands that honour `--active`.
_UV_ACTIVE = frozenset({"run", "sync", "add", "remove"})
#: Options that name an install target that is no environment, or the system one.
_NOT_A_VENV = ("--target", "--prefix", "--system", "-t")
_PY_OPTS = ("--python", "-p")
#: The length of a short option (`-p`), whose value may follow it in the same word.
_SHORT = 2


def _name(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _assigned(words: list[str]) -> dict[str, str]:
    """The `VAR=x` assignments in front of the command (`VIRTUAL_ENV=/x uv pip install`,
    `env VIRTUAL_ENV=/x ...`)."""
    out: dict[str, str] = {}
    for w in words:
        if "=" in w and not w.startswith("-") and w.split("=", 1)[0].isidentifier():
            k, v = w.split("=", 1)
            out[k] = v
        elif w != "env":
            break
    return out


def _value(args: list[str], opts: tuple[str, ...]) -> str | None:
    """The value of the first of ``opts`` in ``args`` (`--python X`, `--python=X`, `-pX`)."""
    for i, a in enumerate(args):
        for o in opts:
            if a == o:
                return args[i + 1] if i + 1 < len(args) else ""
            if a.startswith(o + "="):
                return a.split("=", 1)[1]
            if len(o) == _SHORT and a.startswith(o) and not a.startswith("--") and len(a) > _SHORT:
                return a[_SHORT:]
    return None


def _has(args: list[str], opts: tuple[str, ...]) -> bool:
    return any(a == o or a.startswith(o + "=") for a in args for o in opts)


def _uv(rest: list[str]) -> tuple[str, str, list[str]] | None:
    if rest[:1] == ["pip"] and len(rest) > 1 and rest[1] in _UV_PIP_WRITES:
        return "uv-pip", "", rest[2:]
    if rest and rest[0] in _UV_ACTIVE and "--active" in rest:
        return "uv-active", "", rest[1:]
    return None


def _python_pip(head: list[str]) -> tuple[str, str, list[str]] | None:
    """`python [opts] -m pip install|uninstall ...`."""
    rest = head[1:]
    for i, w in enumerate(rest[:-1]):
        if w == "-m":
            tail = rest[i + 2 :]
            if _PIP.match(rest[i + 1]) and tail and tail[0] in _PIP_WRITES:
                return "pip", head[0] if "/" in head[0] else "", tail[1:]
            return None
        if not w.startswith("-"):
            return None
    return None


def _classify(head: list[str]) -> tuple[str, str, list[str]] | None:
    """``(kind, interpreter, args)`` for a command that writes an environment, else None.
    ``kind`` is ``uv-pip``, ``pip`` (``interpreter`` the explicit pip/python path, or "") or
    ``uv-active``."""
    if not head:
        return None
    cmd = _name(head[0])
    if cmd == "uv":
        return _uv(head[1:])
    if _PIP.match(cmd):
        rest = head[1:]
        ok = rest[:1] and rest[0] in _PIP_WRITES
        return ("pip", head[0] if "/" in head[0] else "", rest[1:]) if ok else None
    return _python_pip(head) if _PYTHON.match(cmd) else None


def _linked_top(cwd: Path) -> Path | None:
    """The top of the LINKED worktree ``cwd`` is in; None in the primary checkout or outside git."""
    r = git.run(cwd, "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir")
    if not r.ok:
        return None
    try:
        top, git_dir, common = r.out.split("\n")[:3]
    except ValueError:
        return None
    if (cwd / git_dir).resolve() == (cwd / common).resolve():
        return None
    return Path(top).resolve()


def _inside(path: str | Path, top: Path, cwd: Path) -> bool:
    p = Path(path).expanduser()
    p = (p if p.is_absolute() else cwd / p).resolve()
    return p == top or top in p.parents


def _nearest_venv(cwd: Path) -> Path | None:
    """The `.venv` uv's discovery finds with nothing activated: the nearest one walking up."""
    for d in (cwd, *cwd.parents):
        if (d / ".venv" / "pyvenv.cfg").is_file():
            return d / ".venv"
    return None


def _target(kind: str, interp: str, args: list[str], cwd: Path, venv: str) -> str | None:
    """The environment the command writes, as a path ("" when unknown, None when it is no
    environment or the project's own)."""
    if kind == "uv-active":
        return venv or None
    if _has(args, _NOT_A_VENV):
        return None
    if kind == "uv-pip":
        named = _value(args, _PY_OPTS)
        if named is not None:
            return named
        if venv:
            return venv
        found = _nearest_venv(cwd)
        return str(found) if found else None
    if interp:
        return interp
    return venv or ""


def refusal(
    words: list[str], cwd: str | Path, env: Mapping[str, str], lifted: set[str]
) -> Refusal | None:
    """The refusal for an install from a linked worktree into an environment outside it."""
    if LIFT in lifted or ENTRY in lifted:
        return None
    hit = _classify(_head(words))
    if hit is None:
        return None
    kind, interp, args = hit
    cwd = Path(cwd or Path.cwd()).resolve()
    top = _linked_top(cwd)
    if top is None:
        return None
    venv = _assigned(words).get("VIRTUAL_ENV") or env.get("VIRTUAL_ENV", "")
    target = _target(kind, interp, args, cwd, venv)
    if target is None or (target and _inside(target, top, cwd)):
        return None
    return Refusal(ENTRY, " ".join(words)[:200], _instead(top, target), True, shared_venv=True)


def _instead(top: Path, target: str) -> str:
    where = target or "the activated environment (the shared .venv)"
    return (
        f"use this worktree's own environment: `uv run ...` / `uv sync` (the project .venv in "
        f"{top}), or name it (`uv pip install --python .venv ...`, `.venv/bin/pip ...`). "
        f"Installing into {where} repoints the shared editable install every agent's ddflow "
        "runs from at this tree (lift: DDFLOW_HOOKS_ALLOW=shared-venv)"
    )
