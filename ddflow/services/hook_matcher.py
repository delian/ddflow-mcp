"""The tools an installed pre-tool hook is not asked about, and who may change that (B1704d29093).

A harness calls a hook only for the tools its group's `matcher` names. A project whose hook was
installed before ddflow judged file writes keeps `Bash` there: refreshing the hook's command left
the matcher alone, so no edit ever reached the lease check, and nothing said so.

`unasked` names the tools missing; `hooks status`, doctor and the brief show it. `widen` adds them.
It changes what every agent of the project is refused, so it is for a person's own `ddflow hooks
install`: an agent's install, an upgrade and `adopt` leave the matcher and say what is missing.

Ports and adapters: a service over `claudehooks`' reading and writing of the settings file; no new
port.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import claudehooks as CH


def _wanted(repo: Path, h: CH.HookSpec) -> list[str]:
    matcher = CH.matcher_of(repo, h)
    return [m for m in (matcher or "").split("|") if m]


def _asks(matcher: Any, tool: str) -> bool:
    """Whether a group with ``matcher`` is asked about ``tool``. No matcher, "" and "*" match every
    tool; one that is no valid pattern is read as naming nothing."""
    if matcher in (None, "", "*"):
        return True
    try:
        return re.fullmatch(str(matcher), tool.strip("^$").replace("\\", "")) is not None
    except re.error:
        return False


def _is_pattern(matcher: Any) -> bool:
    """Whether ``matcher`` can be kept: one that is no valid pattern names nothing, and would spoil
    whatever is added to it."""
    try:
        re.compile(str(matcher))
    except re.error:
        return False
    return True


def _ours(data: dict[str, Any], h: CH.HookSpec, path: Path) -> list[dict[str, Any]]:
    """The groups that hold our hook."""
    groups = CH._groups(data, h.event)
    return [g for g in groups if any(CH._ours(x, h.marker) for x in CH._hooks_of(g, path))]


def unasked(repo: Path, h: CH.HookSpec) -> list[str]:
    """The tools our installed ``h`` should be asked about and is not; [] when it is not
    installed, takes no matcher, or the settings file cannot be read (its own finding)."""
    path = CH.settings_path(repo, h.file)
    try:
        groups = _ours(CH._read(path), h, path)
    except CH.SettingsError:
        return []
    if not groups:
        return []
    return [t for t in _wanted(repo, h) if not any(_asks(g.get("matcher"), t) for g in groups)]


def lag(repo: Path, h: CH.HookSpec) -> str:
    """One line naming what the hook misses, or ""."""
    missing = unasked(repo, h)
    if not missing:
        return ""
    tools = ", ".join(t.strip("^$").replace("\\", "") for t in missing)
    return (
        f"the {h.event} hook in {h.file} is not asked about {tools}, so those writes are not "
        f"checked against the leases. A person adds them: `ddflow hooks install {h.flag}` in their "
        "own shell; it applies to every agent of this project"
    )


def widen(repo: Path, h: CH.HookSpec) -> str:
    """Add the missing tools to our hook's group, keeping what it names; "" when none is missing. A
    group our hook shares with others keeps its matcher, and ours moves to one of its own."""
    missing = unasked(repo, h)
    if not missing:
        return ""
    path = CH.settings_path(repo, h.file)
    data = CH._read(path)
    group = _ours(data, h, path)[0]
    matcher = "|".join([str(group["matcher"])] * _is_pattern(group["matcher"]) + missing)
    own = [x for x in group["hooks"] if CH._ours(x, h.marker)]
    if len(own) == len(group["hooks"]):
        group["matcher"] = matcher
    else:
        group["hooks"] = [x for x in group["hooks"] if not CH._ours(x, h.marker)]
        data["hooks"][h.event].append({"matcher": matcher, "hooks": own})
    CH._write(path, data)
    return f"the {h.event} hook in {path} is now asked about {', '.join(missing)} too"
