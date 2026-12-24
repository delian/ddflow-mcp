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
from . import guard_runs as GR
from .forbidden_discard import Refusal, _head
from .forbidden_discard_paths import no_repository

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
#: uv global options (and `uv pip` ones before the subcommand) whose value is the next word.
_UV_VALUED = frozenset(
    {
        "--directory",
        "--project",
        "--config-file",
        "--cache-dir",
        "--color",
        "--python-preference",
        "--python-fetch",
        "--allow-insecure-host",
        "--index",
        "--default-index",
        "--index-url",
    }
)
#: pip global options whose value is the next word.
_PIP_VALUED = frozenset(
    {
        "--log",
        "--proxy",
        "--retries",
        "--timeout",
        "--exists-action",
        "--trusted-host",
        "--cert",
        "--client-cert",
        "--cache-dir",
        "--python",
        "--keyring-provider",
        "--use-feature",
        "--use-deprecated",
        "--progress-bar",
    }
)
#: The length of a short option (`-p`), whose value may follow it in the same word.
_SHORT = 2


def _name(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _assigned(words: list[str]) -> dict[str, str]:
    """The `VAR=x` assignments in front of the command (`VIRTUAL_ENV=/x uv pip install`,
    `env VIRTUAL_ENV=/x ...`); an empty one (`VIRTUAL_ENV= ...`) is kept: it clears the variable."""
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
    return any(_value(args, (o,)) is not None for o in opts if o.startswith("-")) or any(
        a in opts for a in args
    )


def _skip_options(args: list[str], valued: frozenset[str]) -> list[str]:
    """``args`` from the first word that is not a global option on (`uv -q --directory X pip ...`
    is `pip ...`; `pip --log f -q install` is `install ...`)."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in valued else 1
    return args[i:]


def _uv(rest: list[str]) -> tuple[str, str, list[str]] | None:
    rest = _skip_options(rest, _UV_VALUED)
    if rest[:1] == ["pip"]:
        sub = _skip_options(rest[1:], _UV_VALUED)
        if sub and sub[0] in _UV_PIP_WRITES:
            return "uv-pip", "", sub[1:]
        return None
    if rest and rest[0] in _UV_ACTIVE and "--active" in rest:
        return "uv-active", "", rest[1:]
    return None


def _pip(interp: str, args: list[str]) -> tuple[str, str, list[str]] | None:
    """`pip [global opts] install|uninstall ...`; pip's own `--python X` names the target
    interpreter (kept in the args, where `_target` reads it)."""
    sub = _skip_options(args, _PIP_VALUED)
    if not (sub[:1] and sub[0] in _PIP_WRITES):
        return None
    named = _value(args[: len(args) - len(sub)], ("--python",))
    extra = ["--python", named] if named is not None else []
    return "pip", interp if "/" in interp else "", [*extra, *sub[1:]]


def _python_pip(head: list[str]) -> tuple[str, str, list[str]] | None:
    """`python [opts] -m pip install|uninstall ...` (`-mpip` and valued `-W x` / `-X y` too)."""
    rest = head[1:]
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        w = rest[i]
        if w in ("-c", "-", "--"):
            return None  # an inline program, stdin or a script: not a module run
        if w == "-m" and i + 1 >= len(rest):
            return None  # a bare `python -m`: no module named
        if w == "-m" or (w.startswith("-m") and len(w) > _SHORT):
            mod, tail = (rest[i + 1], rest[i + 2 :]) if w == "-m" else (w[_SHORT:], rest[i + 1 :])
            return _pip(head[0], tail) if _PIP.match(mod) else None
        i += 2 if w in ("-W", "-X") else 1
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
        return _pip(head[0], head[1:])
    return _python_pip(head) if _PYTHON.match(cmd) else None


def _linked_top(cwd: Path) -> Path | None:
    """The top of the LINKED worktree ``cwd`` is in; None in the primary checkout or outside git."""
    r = git.run(cwd, "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir")
    if not r.ok:
        if not no_repository(r):
            GR.unchecked(f"an install into the shared .venv, because git could not name {cwd}")
        return None
    try:
        top, git_dir, common = r.out.split("\n")[:3]
    except ValueError:
        return None
    if (cwd / git_dir).resolve() == (cwd / common).resolve():
        return None
    return Path(top).resolve()


def _expand(word: str) -> Path:
    """``word`` with a leading `~` expanded; an unknown `~user` stays literal (as bash leaves it)."""
    try:
        return Path(word).expanduser()
    except RuntimeError:
        return Path(word)


def _inside(path: str | Path, top: Path, cwd: Path) -> bool:
    p = _expand(str(path))
    p = (p if p.is_absolute() else cwd / p).resolve()
    return p == top or top in p.parents


def _nearest_venv(cwd: Path) -> Path | None:
    """The `.venv` uv's discovery finds with nothing activated: the nearest one walking up."""
    for d in (cwd, *cwd.parents):
        if (d / ".venv" / "pyvenv.cfg").is_file():
            return d / ".venv"
    return None


def _path_like(value: str, cwd: Path) -> bool:
    """Whether a `--python` value names a path (not a version or a name found on PATH)."""
    return "/" in value or value.startswith((".", "~")) or (cwd / value).exists()


def _target(kind: str, interp: str, args: list[str], cwd: Path, venv: str) -> str | None:
    """The environment the command writes, as a path ("" when unknown, None when it is no
    environment or the project's own)."""
    if kind == "uv-active":
        return venv or None
    if _has(args, _NOT_A_VENV):
        return None
    named = _value(args, _PY_OPTS if kind == "uv-pip" else ("--python",))
    if named is not None:
        # A version or a bare name (`3.12`, `python3`) is not a path.
        if _path_like(named, cwd):
            return named
        # uv's discovery tries the activated environment first; pip re-executes the named
        # interpreter from PATH, which this guard cannot see: unknown.
        return venv if kind == "uv-pip" else ""
    if kind == "uv-pip":
        if venv:
            return venv
        found = _nearest_venv(cwd)
        return str(found) if found else None
    return interp or venv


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
    cwd = _uv_directory(_head(words), cwd)
    assigned = _assigned(words)
    venv = assigned["VIRTUAL_ENV"] if "VIRTUAL_ENV" in assigned else env.get("VIRTUAL_ENV", "")
    target = _target(kind, interp, args, cwd, venv)
    if target is None or (target and _inside(target, top, cwd)):
        return None
    return Refusal(ENTRY, " ".join(words)[:200], _instead(top, target), True, shared_venv=True)


def _uv_directory(head: list[str], cwd: Path) -> Path:
    """Where `uv --directory DIR ...` runs: uv changes to DIR before discovery."""
    if not head or _name(head[0]) != "uv":
        return cwd
    d = _value(head[1:], ("--directory",))
    if not d:
        return cwd
    p = _expand(d)
    return (p if p.is_absolute() else cwd / p).resolve()


def _instead(top: Path, target: str) -> str:
    where = target or "the activated environment (the shared .venv)"
    return (
        f"use this worktree's own environment: `uv run ...` / `uv sync` (the project .venv in "
        f"{top}), or name it (`uv pip install --python .venv ...`, `.venv/bin/pip ...`). "
        f"Installing into {where} repoints the shared editable install every agent's ddflow "
        "runs from at this tree (lift: DDFLOW_HOOKS_ALLOW=shared-venv)"
    )
