"""Onboarding stage 1: approving the project's MCP servers, which fails silently when wrong.

A project `.mcp.json` server Claude Code was never told to trust does not start, and
nothing errors: interactive sessions show an approval prompt, unattended ones cannot, and
a server that never starts is the queue itself. The approval is recorded as
``enabledMcpjsonServers`` in the COMMITTED ``.claude/settings.json``, so every clone and
worktree session inherits it.

Only project files are written. User settings are never edited: per Claude Code's own
documentation (code.claude.com/docs/en/mcp), a ``disabledMcpjsonServers`` entry in ANY
settings file rejects a server in every permission mode, so one is REPORTED here, never
overridden.

(B-onboard-harness also copied a sibling project's machine-local config and wrote a shell
wrapper for a PYTHONPATH-pinned entry. Nothing called either and no planned work would, so
B-uni-dead-code removed them; the onboard prompt describes both steps for the operator.)
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

from ..adapters import fs as _fs
from ..infra.fsio import Unreadable, read_json
from . import hookwriters as HW
from .adopt import SHAPE_MCP_SERVERS, SHAPE_TOML, Refused, get_servers
from .claudehooks import SettingsError, _read, _write
from .mcpconfig import SHAPE_CORDIS_PATCH, _launch_of, _serves, cordis_rows, cordis_servers

#: Claude Code's COMMITTED project settings. Deliberately not `settings.local.json`:
#: approval has to reach every clone and every worktree session, and an untracked local
#: file is checked out by nobody.
SETTINGS_REL = ".claude/settings.json"
#: The project MCP file whose servers that setting gates.
MCP_REL = ".mcp.json"
ENABLED_KEY = "enabledMcpjsonServers"
DISABLED_KEY = "disabledMcpjsonServers"
#: The one server onboarding approves by itself, and the scripts that start it.
OWN = "ddflow"
_SCRIPTS = frozenset({"ddflow", "ddflow-mcp"})
_PYTHON = re.compile(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?[tw]?")
#: `docker run IMAGE`: the fewest words that run anything.
_RUN_AND_IMAGE = 2


class HarnessError(ValueError):
    """A harness file exists and cannot be read as what it must be; nothing was written."""


def project_servers(
    repo: Path, *, mcp_rel: str = MCP_REL, shape: str = SHAPE_MCP_SERVERS
) -> dict[str, Any]:
    """Every MCP server registered in the project, by name.

    Read with `adopt.get_servers`, the same shape vocabulary the writer places them
    with: a second reader that guessed `mcpServers` would drift from the one that wrote
    the file, and a wrong key is valid JSON that is silently ignored.
    """
    path = Path(repo) / mcp_rel
    if not path.is_file():
        return {}
    if shape == SHAPE_TOML:
        try:
            servers = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers", {})
        except (OSError, ValueError) as exc:
            raise HarnessError(f"{mcp_rel} could not be read ({exc}); fix it by hand") from exc
        if not isinstance(servers, dict):
            raise HarnessError(f"{mcp_rel}: `mcp_servers` is not a table; fix it by hand")
        return dict(servers)
    if shape == SHAPE_CORDIS_PATCH:
        try:
            rows = cordis_rows(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HarnessError(f"{mcp_rel} could not be read ({exc}); fix it by hand") from exc
        if rows is None:
            raise HarnessError(f"{mcp_rel}: a ddflow-row line is not JSON; fix it by hand")
        return cordis_servers(rows)
    data = read_json(path)
    if isinstance(data, Unreadable) and data.kind == "not-object":
        raise HarnessError(f"{mcp_rel} is not a JSON object; fix it by hand")
    if isinstance(data, Unreadable):
        raise HarnessError(f"{mcp_rel} could not be read ({data.detail}); fix it by hand")
    return get_servers(data, shape)


def registered_entry(repo: Path, name: str = "ddflow", *, mcp_rel: str = MCP_REL) -> Any:
    """The entry the harness will actually start for `name`, or None."""
    return project_servers(repo, mcp_rel=mcp_rel).get(name)


def starts_ddflow(entry: object) -> bool:
    """Whether a stored server entry starts ddflow, in one of the ways `ddflow adopt` writes: its
    script (also as `uvx ddflow-mcp`), `python -m ddflow...` with or without the `-P` it writes
    before the `-m`, or `docker run` of its image with nothing but the options adopt uses. Judged by position, never by the word appearing somewhere;
    the name an entry is filed under says nothing. The code behind the name (whose image, which
    PYTHONPATH) cannot be told from the entry."""
    launch = _launch_of(entry)
    if launch is None:
        return False
    command, args = Path(launch[0]).name.removesuffix(".exe"), launch[1]
    first = Path(args[0]).name if args else ""
    if command in _SCRIPTS:
        return True
    if command == "uvx":
        return re.split("[=@<>~!]", first)[0] in _SCRIPTS
    if command == "docker":
        return _runs_ddflow_image(args)
    if first == "-P":  # not the code of the directory it starts in; no other option is ddflow's
        args = args[1:]
    module = args[1] if args[:1] == ["-m"] and len(args) > 1 else ""
    return _PYTHON.fullmatch(command) is not None and module.split(".")[0] == OWN


def _runs_ddflow_image(args: list[str]) -> bool:
    """`run [adopt's options] IMAGE` with IMAGE named ddflow, and no command after it."""
    if args[:1] != ["run"] or len(args) < _RUN_AND_IMAGE:
        return False
    options, valued = args[1:-1], False
    for option in options:
        if valued:  # the volume of a `-v`
            valued = False
        elif option == "-v":
            valued = True
        elif option not in ("-i", "--rm") and not option.startswith("--add-host="):
            return False
    return not valued and Path(args[-1]).name.partition(":")[0] == OWN


def _not_ours(servers: dict[str, Any], mcp_rel: str, enabled_key: str, where: str) -> str:
    """Why the entry named ddflow is not approved, "" when it starts ddflow or is not there."""
    if OWN not in servers or starts_ddflow(servers[OWN]):
        return ""
    return (
        f"the server named {OWN} in {mcp_rel} starts `{_starts(servers[OWN])}`, which is not a "
        f"launch ddflow writes, so it is not approved; write its entry again with `ddflow adopt`, "
        f"or, for a wrapper of their own, the operator adds {OWN} to {enabled_key} in {where}"
    )


def _starts(entry: object) -> str:
    """What an entry starts, for the operator: its first words, which name the program (a later
    argument may be a secret)."""
    launch = _launch_of(entry)
    return " ".join((launch[0], *launch[1][:2]))[:120] if launch else "a remote or unreadable entry"


def _others(servers: dict[str, Any], known: list[str], enabled_key: str, where: str) -> list[str]:
    """One line per server that is not ddflow's and that nobody decided on yet, and one when the
    name ddflow is approved and its entry starts something else."""
    lines = [
        f"NOT approved, yours to decide: {name} (starts `{_starts(entry)}`). To start it, the "
        f"operator adds its name to {enabled_key} in {where}"
        for name, entry in servers.items()
        if name != OWN and name not in known
    ]
    if OWN in servers and OWN in known and not starts_ddflow(servers[OWN]):
        lines.append(
            f"check this: {OWN} is approved in {where}, and its entry starts "
            f"`{_starts(servers[OWN])}`, which is not a launch ddflow writes"
        )
    return lines


def enable_project_servers(
    repo: Path,
    *,
    mcp_rel: str = MCP_REL,
    settings_rel: str = SETTINGS_REL,
    enabled_key: str = ENABLED_KEY,
    disabled_key: str = DISABLED_KEY,
    shape: str = SHAPE_MCP_SERVERS,
) -> list[str]:
    """Approve ddflow's own server in the committed project settings, and only that one (operator
    decision Qc068875a8f): a server another entry of the project file brings in would run with the
    operator's rights, so each is listed for them to decide.

    Ports and adapters: a service; the project file is read with `project_servers` (infra
    `read_json`) and the settings are read and written by `claudehooks`; no new port.

    Returns action lines; a server the operator put in `disabledMcpjsonServers` is a
    `Refused`, because that list "blocks it in every permission mode" and silently
    clearing it would reverse a decision this function has no mandate to touch.

    Raises `SettingsError` (from `claudehooks`) for a settings file that cannot be read
    or holds a non-list where these keys belong: rewriting such a file would drop
    whatever the operator was halfway through writing.
    """
    servers = project_servers(repo, mcp_rel=mcp_rel, shape=shape)
    if not servers:
        return [f"no servers registered in {mcp_rel}; nothing to approve"]
    names = [OWN] if OWN in servers else []
    path = Path(repo) / settings_rel
    data = _read(path)
    # `.get(KEY, [])`, NOT `.get(KEY) or []`: a falsy non-list (`{}`, `""`, `false`)
    # would be silently replaced by a list, rewriting exactly the malformed file the
    # type check below exists to leave alone (rubber_duck on 91c639e).
    enabled = data.get(enabled_key, [])
    denied = data.get(disabled_key, [])
    for key, value in ((enabled_key, enabled), (disabled_key, denied)):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise SettingsError(f"{path}: `{key}` is not a list of names; not touching it")
    others = _others(servers, [*enabled, *denied], enabled_key, settings_rel)
    if OWN not in [*enabled, *denied] and (
        why := _not_ours(servers, mcp_rel, enabled_key, settings_rel)
    ):
        return [Refused(why), *others]
    add = [n for n in names if n not in enabled and n not in denied]
    refused = [
        Refused(
            f"{n} is listed in {disabled_key} in {settings_rel}, which rejects it in every "
            f"permission mode; remove it there first if the operator wants it started"
        )
        for n in names
        if n in denied
    ]
    if add:
        data[enabled_key] = [*enabled, *add]
        _write(path, data)
        done = (
            f"approved {', '.join(add)} in {settings_rel} ({enabled_key}); the agent "
            f"may still show its one-time workspace-trust dialog in a folder it has not trusted"
        )
    elif refused:
        done = f"nothing added in {settings_rel}: {OWN} is disabled there"
    elif names:
        done = f"{OWN} is already approved in {settings_rel}"
    else:
        done = f"no {OWN} server in {mcp_rel}; nothing to approve"
    return [done, *refused, *others]


def mcp_registered(repo: Path, h: Any) -> bool | None:
    """Is a ``ddflow`` server in the agent's project MCP file? None when the file exists and
    cannot be read: unknown is not absent."""
    path = Path(repo) / h.mcp.path
    if not path.is_file():
        return False
    if h.mcp.shape == SHAPE_TOML:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # TOMLDecodeError and UnicodeDecodeError are ValueErrors
            return None
        servers = data.get("mcp_servers", {})
        return "ddflow" in servers if isinstance(servers, dict) else None
    if h.mcp.shape == SHAPE_CORDIS_PATCH:
        try:
            rows = cordis_rows(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return None if rows is None else "ddflow" in cordis_servers(rows)
    data = read_json(path)
    if isinstance(data, Unreadable):
        return None
    return "ddflow" in get_servers(data, h.mcp.shape)


_MISSING: Any = object()


def _ddflow_entry(repo: Path, h: Any) -> object:
    """The stored ``ddflow`` server entry whatever the file's shape, or ``_MISSING`` when it is
    absent or the file cannot be read (reported elsewhere). A stored null IS an entry."""
    path = Path(repo) / h.mcp.path
    try:
        if h.mcp.shape == SHAPE_TOML:
            servers = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers", {})
            return servers.get("ddflow", _MISSING) if isinstance(servers, dict) else _MISSING
        if h.mcp.shape == SHAPE_CORDIS_PATCH:
            rows = cordis_rows(path.read_text(encoding="utf-8"))
            return _MISSING if rows is None else cordis_servers(rows).get("ddflow", _MISSING)
    except (OSError, ValueError):
        return _MISSING
    data = read_json(path)
    return (
        _MISSING
        if isinstance(data, Unreadable)
        else get_servers(data, h.mcp.shape).get("ddflow", _MISSING)
    )


def mcp_launch_problem(repo: Path, h: Any) -> str:
    """Why the registered ddflow server could not be STARTED, or "" when it can. A file that
    names ddflow is not a server that runs: a command that resolves to nothing, or an entry with
    none (and no remote address), makes the agent list no tools with no error anywhere
    (B-cursor-mcp-tools-missing)."""
    if not h.mcp.path:
        return ""
    entry = _ddflow_entry(repo, h)
    if entry is _MISSING:
        return ""
    launch = _launch_of(entry)
    if launch is None:
        return "" if _serves(entry) else "the entry has neither a command to start nor a URL"
    cmd = launch[0]
    found = _fs.which(cmd) if "/" not in cmd else _fs.which(str(Path(repo) / cmd))
    return "" if found else f"its command {cmd!r} does not resolve to an executable"


def _step(step: str, status: str, detail: str) -> dict[str, str]:
    return {"step": step, "status": status, "detail": detail}


def onboard_steps(repo: Path, h: Any, *, apply: bool) -> list[dict[str, str]]:
    """The onboarding steps for one agent, each read from its descriptor.

    ``status`` is ``done`` (nothing to do, or done now), ``todo`` (needed, and ``apply`` was
    not given), ``refused`` (the operator's own setting stands in the way), ``unknown`` (a
    file could not be read, or the descriptor does not say) or ``n/a`` (the agent has no such
    step). A step is never ``done`` on a guess.
    """
    steps: list[dict[str, str]] = []
    reg = mcp_registered(repo, h) if h.mcp.path else None
    if not h.mcp.path:
        steps.append(_step("mcp", "n/a", "the agent has no project MCP file; see its delta doc"))
    elif reg is None:
        steps.append(_step("mcp", "unknown", f"{h.mcp.path} cannot be read"))
    elif not reg:
        steps.append(
            _step("mcp", "todo", f"no ddflow server in {h.mcp.path}: ddflow adopt --agents {h.id}")
        )
    else:
        steps.append(_step("mcp", "done", f"ddflow is registered in {h.mcp.path}"))
    steps.append(_approval(repo, h, reg, apply))
    steps.append(_hooks(repo, h, apply))
    return steps


def _proposed_approval(repo: Path, m: Any) -> dict[str, str]:
    """The approve step as it stands, nothing written. ``m``: the descriptor's MCP section. Whatever
    its status, the servers left to the operator are listed.

    Ports and adapters: a service; the settings are read by `claudehooks`, the project file by
    `project_servers` (infra `read_json`); no new port."""
    path = Path(repo) / m.approve_file
    data = _read(path)
    for key in [m.approve_key, *([m.deny_key] if m.deny_key else [])]:
        value = data.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise SettingsError(f"{path}: `{key}` is not a list of names")
    approved, denied = data.get(m.approve_key, []), data.get(m.deny_key or "", [])
    servers = project_servers(repo, mcp_rel=m.path, shape=m.shape)
    if OWN in denied:
        status, said = (
            "refused",
            f"{OWN} is listed in {m.deny_key} in {m.approve_file}, which rejects it "
            "in every permission mode; remove it there first",
        )
    elif OWN in approved:
        status, said = "done", f"{m.approve_key} in {m.approve_file}"
    elif why := _not_ours(servers, m.path, m.approve_key, m.approve_file):
        status, said = "refused", why
    else:
        status, said = "todo", f"{m.approve_key} in {m.approve_file}"
    others = _others(servers, [*approved, *denied], m.approve_key, m.approve_file)
    return _step("approve", status, "; ".join([said, *others]))


def _approval(repo: Path, h: Any, registered: bool | None, apply: bool) -> dict[str, str]:
    m = h.mcp
    if not m.approve_file:
        return _step("approve", "n/a", "the descriptor records no approval step for this agent")
    if not registered:
        return _step(
            "approve", "todo" if registered is False else "unknown", "register the server first"
        )
    try:
        if not apply:
            return _proposed_approval(repo, m)
        lines = enable_project_servers(
            repo,
            mcp_rel=m.path,
            settings_rel=m.approve_file,
            enabled_key=m.approve_key,
            disabled_key=m.deny_key or m.approve_key + "-denied",
            shape=m.shape,
        )
    except (SettingsError, HarnessError) as exc:
        return _step("approve", "unknown", str(exc))
    refused = [x for x in lines if isinstance(x, Refused)]
    return _step("approve", "refused" if refused else "done", "; ".join(map(str, lines)))


def _hooks(repo: Path, h: Any, apply: bool) -> dict[str, str]:
    if h.hooks is None:
        return _step("hooks", "unknown", "hooks are NOT VERIFIED in the descriptor")
    why = HW.unsupported(h)
    if why:
        # "n/a" only for an agent that has no hooks; a style ddflow has no writer for is a
        # step it cannot do, not one that does not exist.
        return _step("hooks", "n/a" if h.hooks.style == "none" else "unknown", why)
    try:
        if apply:
            return _step("hooks", "done", "; ".join(HW.apply(repo, h, "install")))
        rows = HW.state(repo, h)
    except (SettingsError, HW.Unsupported) as exc:
        return _step("hooks", "unknown", str(exc))
    unread = [(s.event, w) for s, on, w in rows if on is None]
    if unread:
        return _step("hooks", "unknown", f"{h.hooks.file} cannot be read: {unread[0][1]}")
    missing = [s.event for s, on, _w in rows if on is False]
    return _step(
        "hooks",
        "todo" if missing else "done",
        f"{h.hooks.file}: {', '.join(missing) or 'installed'}",
    )
