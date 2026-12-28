"""Hook config writers by STYLE, chosen by the descriptor, not by agent name.

An agent's hooks are configured one of a few ways, and the descriptor's ``[hooks]`` says
which: ``style`` picks the writer, ``file`` is where it writes, ``events`` maps the
canonical events to the agent's own names. A new agent that speaks a style already here is
data, not code.

* ``json-groups`` -- the ``{"hooks": {Event: [{matcher?, hooks: [{type, command}]}]}}``
  layout of Claude Code (the descriptor styles ``claude`` and ``gemini``, the latter a dialect name kept for Tabnine now that the Gemini CLI harness is retired,
  which also describe the same layout in Codex, Qwen, Devin, VS Code, Goose, OpenHands and
  Tabnine); ``claudehooks`` reads and writes it and preserves every foreign hook.
* ``flat-list`` -- ``{"version": 1, "hooks": {event: [{command}]}}`` of Cursor and
  Copilot (``flatlist``).
* every other style (cline, cascade, antigravity, plugin) has no writer
  yet: asking for one is a REFUSAL that names the style, never a silent no-op, because a
  hook file in the wrong layout is valid JSON the agent ignores. ``none`` has nothing to
  install.

The hooks written for an agent are the ones ddflow acts on (``INSTALLED``); the table
rows ``claudehooks.HOOKS`` carry for Claude are used while they agree with the
descriptor on the file.
"""

from __future__ import annotations

from pathlib import Path

from ...infra.fsio import file_lock
from .. import claudehooks as CH
from .. import harnessreg as HR
from ..harnessreg import Harness
from . import flatlist

#: Descriptor styles written as ``json-groups``.
JSON_GROUPS = frozenset({"claude", "gemini"})
#: Descriptor styles written as ``flat-list``.
FLAT_LIST = frozenset(flatlist.LAYOUTS)
#: The canonical events ddflow installs a hook for; the others have no work to do yet.
#: ``pre_tool`` carries the write-tool matcher for the PreToolUse event (the Claude Code
#: json-groups dialect); flat-list layouts have no matcher (the hook fires for every tool).
INSTALLED = ("session_start", "prompt", "pre_compact", "pre_tool", "stop", "session_end")
#: The native pre_tool event name whose group takes the write-tool matcher. A style whose
#: pre_tool event is named otherwise carries no matcher, so it keeps none and falls back to
#: the commit-time check.
PRETOOL_WRITE_EVENT = "PreToolUse"


def unsupported(h: Harness) -> str:
    """Why ddflow cannot write ``h``'s hooks, or "" when it can."""
    hk = h.hooks
    if hk is None:
        return f"{h.id}: hooks are NOT VERIFIED in its descriptor"
    if hk.style == "none":
        return f"{h.id} has no hooks to install"
    if hk.style not in JSON_GROUPS | FLAT_LIST:
        return f"{h.id}: no writer for the {hk.style!r} hook style yet"
    parts = Path(hk.file).parts
    if (
        not hk.file.endswith(".json")
        or Path(hk.file).is_absolute()
        or ".." in parts
        or any(c in hk.file for c in "~$:\\")
    ):
        return f"{h.id}: its hook file {hk.file} is not a project JSON file ddflow writes"
    if not [e for e in INSTALLED if e in hk.events]:
        return f"{h.id}: its descriptor maps none of {', '.join(INSTALLED)}"
    return ""


def specs(h: Harness) -> tuple[CH.HookSpec, ...]:
    """The hooks ddflow owns for ``h``: the table's rows when it has them AND they live in the
    descriptor's hook file, else one per installed event, generated from the descriptor."""
    if unsupported(h):  # the descriptor is authoritative, the table included
        return ()
    hk = h.hooks
    assert hk is not None
    # The table's rows only while they agree with the descriptor on where they live.
    if table := tuple(s for s in CH.HOOKS if s.agent == h.id and s.file == hk.file):
        return table
    return tuple(
        CH.HookSpec(
            h.id,
            f"{event.replace('_', '-')}-{h.id}",
            hk.events[event],
            hk.file,
            CH.PRETOOL_MATCHER
            if event == "pre_tool" and hk.events[event] == PRETOOL_WRITE_EVENT
            else None,
            f"the {event.replace('_', ' ')} event reaches ddflow",
            run=f"run {event} --harness {h.id}",
            timeout=30 if event == "session_end" else 0,
            background=event == "stop",
        )
        for event in INSTALLED
        if event in hk.events
    )


def _raw_state(repo: Path, h: Harness) -> list[tuple[CH.HookSpec, bool | None, str]]:
    style = h.hooks.style if h.hooks else ""
    if style in FLAT_LIST:
        return [(s, *flatlist.state(repo, s, style)) for s in specs(h)]
    rows = [(s, *CH.state_spec(repo, s)) for s in specs(h)]
    return [(s, on, why) for s, on, why in rows if on is not False or CH.wanted(repo, s)]


def other_owners(repo: Path, h: Harness) -> list[str]:
    """Other harnesses whose ddflow hooks share ``h``'s hook file (their uninstall comes first)."""
    return _other_installed(repo, h)


def _other_installed(repo: Path, h: Harness) -> list[str]:
    """Other harnesses sharing ``h.hooks.file`` that currently have ddflow hooks in it."""
    if h.hooks is None or unsupported(h):
        return []
    path = CH.settings_path(repo, h.hooks.file)
    if not path.is_file():
        return []
    resolved = path.resolve()
    others: list[str] = []
    for other in HR.load():
        if other.id == h.id or other.hooks is None or unsupported(other):
            continue
        if CH.settings_path(repo, other.hooks.file).resolve() != resolved:
            continue
        if any(on is True for _s, on, _w in _raw_state(repo, other)):
            others.append(other.id)
    return others


def _is_prompt(spec: CH.HookSpec) -> bool:
    return spec.name.split("-")[0] == "prompt"


def apply(repo: Path, h: Harness, action: str, *, prompt_only: bool = False) -> list[str]:
    """Install or remove every hook of ``h`` (``prompt_only``: just prompt capture, what `adopt`
    installs). Raises CH.SettingsError / CH.NewerSettings for a file that must not be touched; a
    harness with no writer raises ``Unsupported``."""
    rows = tuple(s for s in specs(h) if _is_prompt(s) or not prompt_only)
    if not rows:
        raise Unsupported(unsupported(h) or f"{h.id}: no hooks to write")
    assert h.hooks is not None
    style = h.hooks.style
    with file_lock(CH.settings_path(repo, h.hooks.file)):
        if action == "install":
            if others := _other_installed(repo, h):
                names = ", ".join(others)
                raise CH.SettingsError(
                    f"{h.hooks.file} already holds ddflow hooks for {names}; "
                    f"uninstall {names} before installing {h.id}"
                )
        if style in FLAT_LIST:
            run = flatlist.install if action == "install" else flatlist.uninstall
            return [run(repo, s, style) for s in rows]
        act = CH.install_spec if action == "install" else CH.uninstall_spec
        return [msg for s in rows if (msg := act(repo, s))]


def state(repo: Path, h: Harness) -> list[tuple[CH.HookSpec, bool | None, str]]:
    """Each owned hook of ``h`` with its (installed?, why) from the file on disk."""
    rows = _raw_state(repo, h)
    if not rows or h.hooks is None:
        return rows
    others = _other_installed(repo, h)
    if not others:
        return rows
    names = ", ".join(others)
    if any(on is True for _s, on, _w in rows):
        msg = f"{h.hooks.file}: holds ddflow hooks for both {h.id} and {names}; keep only one"
        return [(s, None if on is True else on, msg if on is True else w) for s, on, w in rows]
    msg = f"{h.hooks.file}: holds ddflow hooks for {names}"
    return [(s, on, msg if on is False and not w else w) for s, on, w in rows]


class Unsupported(ValueError):
    """The harness's hook style has no writer; nothing was changed."""
