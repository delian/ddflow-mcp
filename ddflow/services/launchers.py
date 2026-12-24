"""Launchers that point at something that is gone.

A git hook, a Claude Code hook command and an MCP client's `ddflow` entry each RECORD
where ddflow was when they were written: an absolute script path, or an interpreter and
the directory holding the package. Delete that venv, uninstall that tool, remove that
worktree and the record dangles. The git hooks and Claude commands now fall back to
`ddflow` on PATH and then fail open (`enforce.command_line`), which keeps a commit from
being blocked -- and is exactly why this module exists: a check that quietly stopped
running must still be REPORTED, by `ddflow doctor` and `ddflow hooks status`, with the
command that refreshes it.

Nothing here writes anything; it reads the recorded paths back out of the lines
`enforce.command_line` wrote (and out of the older lines that had no fallback).
"""

from __future__ import annotations

import ast
import os
import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..infra import git as G
from ..infra.fsio import Unreadable, read_json
from ..infra.paths import SAFE_PATH
from . import enforce as E
from . import hookwriters as HW
from .adopt import AGENT_TARGETS, MCP_MODULE, _launch_entry, has_been_adopted
from .claudehooks import _ours
from .harness import project_servers
from .harnessreg import load as _harnesses
from .mcpconfig import SHAPE_CORDIS_PATCH, _launch_of, server_entry_for

#: Written by `command_line`: the probe that decides whether the recorded launcher runs.
_PROBE = re.compile(r'\[ -([xf]) "((?:\\.|[^"\\])+)" \]')
#: The characters a probe's path is backslash-escaped for, inside its double quotes.
_ESCAPED = re.compile(r'\\([\\"$`])')
#: Lines written before the fallback existed: `exec "<script or python>"` and the
#: package directory on PYTHONPATH.
_LEGACY_EXEC = re.compile(r'exec "([^"]+)"')
_LEGACY_PYPATH = re.compile(r'PYTHONPATH="([^"$]+)')


@dataclass(frozen=True)
class Dangling:
    where: str  #: what holds the record: a hook file, a settings file, an MCP config
    missing: tuple[str, ...]  #: the recorded paths that no longer exist or are not executable
    fallback: bool  #: True when `ddflow` on PATH still runs it
    fix: str  #: the command that refreshes it
    path: str = ""  #: the file that holds the record (absolute, or relative to the project)
    text: str = ""  #: the whole line, for a finding that is not a dead launcher

    def render(self) -> str:
        if self.text:
            return self.text
        gone = ", ".join(self.missing)
        if self.fallback:
            tail = "it falls back to `ddflow` on PATH for now"
        else:
            tail = "NOTHING runs it: the hook fails open and the check is skipped"
        return f"{self.where} records {gone}, which no longer exists or is not executable; {tail} -- run `{self.fix}`"


def _needs(command: str) -> list[tuple[str, bool]]:
    """(path, must be executable) for each file a hook line needs, in recorded order."""
    found = [(_ESCAPED.sub(r"\1", p), f == "x") for f, p in _PROBE.findall(command)]
    if not found:
        found = [(p, True) for p in _LEGACY_EXEC.findall(command)]
        found += [(f"{r}/ddflow/__init__.py", False) for r in _LEGACY_PYPATH.findall(command)]
    return list(dict.fromkeys(found))


def _gone(needs: list[tuple[str, bool]]) -> tuple[str, ...]:
    """What is missing -- or no longer executable, which the hook's `[ -x ]` probe also
    treats as gone, so it quietly takes the fallback."""
    return tuple(p for p, x in needs if not (os.access(p, os.X_OK) if x else os.path.exists(p)))


def _on_path() -> bool:
    return shutil.which("ddflow") is not None


def check_command(where: str, command: str, fix: str, path: str = "") -> Dangling | None:
    """A hook command line whose recorded launcher is gone, or None."""
    missing = _gone(_needs(command))
    # Only a line written WITH the fallback has one; an older line execs its dead path.
    return (
        Dangling(where, missing, _on_path() and bool(_PROBE.search(command)), fix, path)
        if missing
        else None
    )


def check_hook_file(path: Path, fix: str = "ddflow hooks install") -> Dangling | None:
    try:
        text = path.read_text("utf-8", errors="replace")
    except OSError:
        return None
    return check_command(f"the git hook {path}", text, fix, str(path))


def _commands(data: Any) -> list[str]:
    """Every hook command string in a harness hook file: the nested layout's
    ``{matcher?, hooks: [{command}]}`` groups and the flat layout's ``[{command | bash}]``."""
    out: list[str] = []
    hooks = data.get("hooks") if isinstance(data, dict) else None
    for groups in (hooks or {}).values() if isinstance(hooks, dict) else ():
        for g in groups if isinstance(groups, list) else ():
            if not isinstance(g, dict):
                continue
            inner = g.get("hooks")
            for h in inner if isinstance(inner, list) else [g]:
                if not isinstance(h, dict):
                    continue
                for key in ("command", "bash"):
                    if isinstance(h.get(key), str):
                        out.append(h[key])
    return out


def _hook_specs() -> list:
    """Every hook ddflow owns, for every harness whose descriptor ddflow can write."""
    return [s for hs in _harnesses() for s in HW.specs(hs)]


def check_settings(repo: Path) -> list[Dangling]:
    """ddflow's own hook commands in each hook-writing harness's settings file (`.claude/settings.json`, ...)."""

    # Every hook ddflow installs, the pre-compact one included (B4af8a88294): the table
    # is the list, so a hook added to it is checked here without anyone remembering to.
    rows = _hook_specs()
    ours = tuple(dict.fromkeys(s.marker for s in rows))
    flags: dict[str, list[str]] = {}
    for s in rows:
        flags.setdefault(s.file, [])
        if s.flag not in flags[s.file]:
            flags[s.file].append(s.flag)
    fix_for = {rel: "ddflow hooks install " + " ".join(fl) for rel, fl in flags.items()}

    out: list[Dangling] = []
    for rel in dict.fromkeys(s.file for s in rows):
        path = Path(repo) / rel
        data = read_json(path)
        if isinstance(data, Unreadable):
            continue
        for cmd in _commands(data):
            if any(_ours({"command": cmd}, m) for m in ours):
                if d := check_command(f"the hook command in {rel}", cmd, fix_for[rel], rel):
                    out.append(d)
    return out


def _entry_parts(entry: Any) -> tuple[str, dict[str, str]]:
    """(command, env) from an MCP server entry in any agent's shape."""
    if not isinstance(entry, dict):
        return "", {}
    cmd = entry.get("command")
    if isinstance(cmd, list):  # opencode: one array holding the arguments too
        cmd = cmd[0] if cmd and isinstance(cmd[0], str) else ""
    env = entry.get("env") or entry.get("environment") or {}
    return (cmd if isinstance(cmd, str) else ""), (env if isinstance(env, dict) else {})


def mcp_entries(repo: Path) -> Iterator[tuple[str, Any]]:
    """`(config path, ddflow server entry)` of every agent config the project has, each read by
    its declared shape (JSON, Codex TOML, the Cordis overlay); an unreadable one is skipped."""
    for rel, entry, _shape in _shaped_entries(repo):
        yield rel, entry


def _shaped_entries(repo: Path) -> Iterator[tuple[str, Any, str]]:
    """`mcp_entries`, each with the shape its file stores servers in."""
    seen: set[str] = set()
    for target in AGENT_TARGETS.values():
        rel = target.config
        if not rel or rel in seen:
            continue
        seen.add(rel)
        try:
            entry = project_servers(repo, mcp_rel=rel, shape=target.shape).get("ddflow")
        except (ValueError, AttributeError):  # HarnessError is a ValueError
            continue
        yield rel, entry, target.shape


#: The interpreter by the names it is started with; `py` is the Windows launcher.
_PYTHON = re.compile(r"(py|pypy|python)[\d.]*[tdmw]*(_d)?(-dbg)?(\.exe)?$", re.I)
#: The calls that run or import a module by its name.
_BY_NAME = ("run_module", "import_module", "__import__")


def _code_runs_ddflow(code: str, argv: list[str]) -> bool:
    """Whether the text of a `-c` imports ddflow: by a statement, by a call that names it, or by
    a call that takes a name from somewhere else while ``argv`` holds ddflow's."""

    def ours(name: Any) -> bool:
        return isinstance(name, str) and name.partition(".")[0] == "ddflow"

    try:
        nodes = list(ast.walk(ast.parse(code)))
    except (SyntaxError, ValueError):
        return False  # Python runs none of it either
    for node in nodes:
        if isinstance(node, ast.Import) and any(ours(a.name) for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and not node.level and ours(node.module):
            return True
        if isinstance(node, ast.Call) and node.args:
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            first = node.args[0]
            if called in _BY_NAME and (
                ours(first.value) if isinstance(first, ast.Constant) else any(map(ours, argv))
            ):
                return True
    return False


def _module_run(args: list[str]) -> tuple[str, str]:
    """(the module Python's own ``args`` run with `-m`, the one-letter options before it);
    ("", "") when they run something else. A `-c` text that imports ddflow counts as running it."""
    flags, rest = "", iter(args)
    for word in rest:
        if word in ("-", "--") or not word.startswith("-"):
            break  # a script, or its standard input
        if word.startswith("--"):
            if word == "--check-hash-based-pycs":
                next(rest, "")
            continue
        for at, letter in enumerate(word[1:], 2):
            if letter in "mcWX":  # takes the rest of the word, or the next one
                value = word[at:] or next(rest, "")
                if letter == "c":
                    return ("ddflow", flags) if _code_runs_ddflow(value, list(rest)) else ("", "")
                if letter == "m":
                    return value, flags
                break
            flags += letter
    return "", ""


def runs_cwd_code(entry: Any) -> bool:
    """Whether an MCP entry starts Python on ddflow without keeping the working directory off
    its path: the server then runs whatever `ddflow` lies in the folder the agent stands in
    (bug B466060d8a2). `-P`, `-I` or PYTHONSAFEPATH keep it off."""
    argv = _launch_of(entry)
    if argv is None or not _PYTHON.match(argv[0].replace("\\", "/").rpartition("/")[2]):
        return False
    module, flags = _module_run(argv[1])
    if module.partition(".")[0] != "ddflow" or set(flags) & {"P", "I"}:
        return False
    # With `-E` Python reads none of its environment variables, this one included.
    return "E" in flags or not _entry_parts(entry)[1].get(SAFE_PATH)


def _before_safe_path(shape: str) -> dict:
    """The entry `adopt` would write here for an agent of ``shape``, as it did before `-P`."""
    entry = {**_launch_entry("python"), "args": ["-m", MCP_MODULE]}
    if shape == SHAPE_CORDIS_PATCH:
        return server_entry_for(shape, {**entry, "serverName": "ddflow"})["config"]
    return server_entry_for(shape, entry)


def cwd_code_by_hand(repo: Path) -> list[str]:
    """The agent configs whose unsafe `ddflow` entry somebody wrote: named, never replaced,
    since the standard line would start another server than theirs, or drop what they added. An
    entry is `adopt`'s own only when it is, to the letter, what `adopt` would have written."""
    return [
        rel
        for rel, entry, shape in _shaped_entries(repo)
        if runs_cwd_code(entry) and entry != _before_safe_path(shape)
    ]


def check_mcp(repo: Path) -> list[Dangling]:
    """The `ddflow` server entry of every agent config the project has."""

    out: list[Dangling] = []
    for rel, entry, shape in _shaped_entries(repo):
        cmd, env = _entry_parts(entry)
        if not cmd:
            continue
        missing: list[str] = []
        if os.path.isabs(cmd):
            missing += _gone([(cmd, True)])
        elif shutil.which(cmd) is None:
            missing.append(cmd)
        root = env.get("PYTHONPATH")
        if isinstance(root, str) and root:
            dirs = [d for d in root.split(os.pathsep) if d]
            if dirs and not any(
                os.path.isfile(os.path.join(d, "ddflow", "__init__.py")) for d in dirs
            ):
                missing.append(f"{dirs[0]}/ddflow")
        if missing:
            out.append(
                Dangling(
                    f"the ddflow MCP entry in {rel}", tuple(missing), False, "ddflow adopt", rel
                )
            )
        elif runs_cwd_code(entry) and entry == _before_safe_path(shape):
            where = f"the ddflow MCP entry in {rel}"
            why = (
                f"{where} has no `-P`: the server runs whatever `ddflow` lies in the folder the "
                "agent stands in, in a worktree of ddflow a branch's unmerged code -- run "
                "`ddflow upgrade --apply` or `ddflow adopt`, then reconnect the server"
            )
            out.append(Dangling(where, (), True, "ddflow adopt", rel, text=why))
    return out


def findings(repo: Path) -> list[Dangling]:
    """Every dangling launcher in this project: git hooks, harness hooks, MCP entries."""

    out: list[Dangling] = []
    try:
        hooks = E.hooks_dir(repo)
    except RuntimeError:
        hooks = None
    if hooks is not None:
        for name in E._hooks():
            path = hooks / name
            if path.is_file() and E.HOOK_MARKER in path.read_text("utf-8", errors="replace"):
                if d := check_hook_file(path):
                    out.append(d)
    out += check_settings(repo)
    out += check_mcp(repo)
    return out


#: The git hooks a clone does not get: hooks are not tracked, so every fresh clone starts
#: without them and `hooks status` is the only thing that says so (Bec9a971c5d).
_CLONE_HOOKS = ("pre-commit", "commit-msg")


def missing_git_hooks(repo: Path, policy: str = "warn") -> list[Dangling]:
    """The managed git hooks an ADOPTED project lacks on this clone, or nothing.

    A NOTE by default -- CI clones are always fresh, and a doctor that failed every
    checkout would be switched off -- but a PROBLEM when `[enforce].commit_without_lease`
    is "block" and the pre-commit hook is the one missing: a block policy with no hook
    enforces nothing. `fallback=True` is what files a finding as a note.
    """

    if not has_been_adopted(repo):
        return []
    try:
        E.hooks_dir(repo)
    except RuntimeError:
        return []
    absent = tuple(n for n in _CLONE_HOOKS if not E.installed(repo, n))
    if not absent:
        return []
    names = " and ".join(absent)
    blocking = policy == "block" and "pre-commit" in absent
    why = (
        'the policy is [enforce].commit_without_lease = "block", so NOTHING enforces it here'
        if blocking
        else "git does not track hooks, so a fresh clone starts without them"
    )
    return [
        Dangling(
            "the git hooks",
            absent,
            not blocking,
            "ddflow hooks install",
            text=f"the managed git hook(s) {names} are not installed in this clone ({why})"
            " -- run `ddflow hooks install`",
        )
    ]


def _tracked(repo: Path, rel: str) -> bool:
    return G.run(repo, "ls-files", "--error-unmatch", "--", rel).ok


def _abs_launch(entry: Any) -> bool:
    """Whether an MCP entry records an absolute path that exists on THIS machine. One that
    does not is another machine's: `check_mcp` reports a dangling `command`/`PYTHONPATH`
    (an entry with no `command` launches nothing, and is out of scope here)."""
    cmd, env = _entry_parts(entry)
    root = env.get("PYTHONPATH")
    dirs = [d for d in root.split(os.pathsep) if d] if isinstance(root, str) else []
    return any(os.path.isabs(p) and os.path.exists(p) for p in [cmd, *dirs])


def _mcp_local(repo: Path) -> list[str]:
    """The agent configs whose `ddflow` MCP entry records a path that exists here."""
    return [rel for rel, entry in mcp_entries(repo) if _abs_launch(entry)]


def _hooks_local(repo: Path) -> list[str]:
    """The harness settings files with a ddflow hook command recording a path here."""
    rows = _hook_specs()
    ours = tuple(dict.fromkeys(h.marker for h in rows))
    out: list[str] = []
    for rel in dict.fromkeys(h.file for h in rows):
        data = read_json(Path(repo) / rel)
        if isinstance(data, Unreadable):
            continue
        if any(
            any(_ours({"command": cmd}, m) for m in ours)
            and any(os.path.isabs(p) and os.path.exists(p) for p, _x in _needs(cmd))
            for cmd in _commands(data)
        ):
            out.append(rel)
    return out


def machine_local_configs(repo: Path) -> list[Dangling]:
    """Tracked agent configs that record an absolute launcher that exists on THIS machine.

    `.mcp.json` and `.claude/settings.json` are committed, but the interpreter and the
    PYTHONPATH `adopt` wrote into them are not shared: on another machine they dangle, and
    whoever adopts or upgrades there rewrites them, so the files flip-flop in git. Only
    reported, never rewritten -- what to write instead is the project's decision.
    """

    local = dict.fromkeys([*_mcp_local(repo), *_hooks_local(repo)])
    held = [rel for rel in local if _tracked(repo, rel)]
    if not held:
        return []
    files = ", ".join(held)
    return [
        Dangling(
            "tracked agent configs",
            tuple(held),
            True,
            "ddflow adopt --launch uvx",
            text=f"{files} (tracked) record an absolute interpreter or PYTHONPATH of the "
            "machine that wrote them; on any other machine they dangle, and doctor there reports a dangling "
            "launcher. Use a machine-independent launch (`ddflow adopt --launch uvx`, or "
            "`ddflow` on PATH) or git-ignore them",
        )
    ]


def fresh_clone(repo: Path, policy: str = "warn") -> list[Dangling]:
    """What a fresh clone of an adopted project lacks or inherits from another machine."""
    return missing_git_hooks(repo, policy) + machine_local_configs(repo)
