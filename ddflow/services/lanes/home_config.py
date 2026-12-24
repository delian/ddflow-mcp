"""A lane's private home config: the MCP door of an agent that has NO launch flag (HR-lane-mcp-inject).

Some agents register MCP servers only in a config file under their own home directory (Hermes:
``config.yaml``, key ``mcp_servers``, the directory moved by ``HERMES_HOME``). The descriptor
names that file, its format, the key that holds the servers and the variable that moves the home
(``[mcp].config_file``, ``config_format``, ``config_key``, ``home_env``); this module builds the
file and writes it into a directory that belongs to the lane, so the operator's real home and
profile are never read or written.

What it writes: ddflow's ONE server entry and the descriptor's explicit ``config_settings``
allowlist, nothing else, and never a secret (the entry's ``env`` is the lane's agent name only;
a key reaches the agent through the process environment). The directory is 0700 and the file
0600, under the lane's own private files so ``prepare.cleanup`` removes them with the lane.

No agent is named here: every agent-specific fact is descriptor data. YAML goes through the
``YamlIo`` port, TOML through ``TomlIo``, files through ``fsio``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ...adapters import toml as TOML
from ...adapters import yamlio as YAML
from ...infra import fsio

#: The agent's home directory, under the lane's private files (``<home>/ddflow-lane/home``).
HOME_DIR = "home"
#: The name ddflow's server goes by in the agent's table.
SERVER = "ddflow"


class HomeConfigError(ValueError):
    """The descriptor's home config cannot be built; the message names the key to change."""


def moved_home(mcp: Any, private: str) -> dict[str, str]:
    """{the user-home directory the agent's home variable moves: where it is under the lane's home,
    with ``private`` the lane's private directory}; ``{}`` when the descriptor moves none."""
    if not (mcp.user_home and mcp.config_file):
        return {}
    return {mcp.user_home.removeprefix("~/"): f"{private}/{HOME_DIR}"}


def scalar(literal: str) -> bool | int | str:
    """A ``config_settings`` value typed by one rule: ``true`` and ``false`` are booleans, plain
    decimal digits an integer, anything else the text as given."""
    if literal in ("true", "false"):
        return literal == "true"
    if literal.isascii() and literal.isdigit():
        return int(literal)
    return literal


def _set(doc: dict[str, Any], dotted: str, value: Any, where: str) -> None:
    """``value`` at the dotted path ``dotted`` of ``doc``, making the tables on the way; a path
    that runs into a non-table, or lands on one that exists, is refused (never merged over)."""
    *parents, leaf = dotted.split(".")
    node = doc
    for part in parents:
        node = node.setdefault(part, {})
        if not isinstance(node, dict):
            raise HomeConfigError(f"{where}: {dotted!r} runs into {part!r}, which is not a table")
    if leaf in node:
        raise HomeConfigError(f"{where}: {dotted!r} is already set; a setting cannot replace it")
    node[leaf] = value


def document(
    mcp: Any,
    entry: dict[str, Any] | None,
    server: str = SERVER,
    route: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """The config as plain data: ``entry`` at ``<config_key>.<server>`` plus the settings.

    ``mcp`` is the descriptor's ``[mcp]``; a setting that would land inside the servers table
    (or replace anything already written) is refused with the descriptor key to change."""
    doc: dict[str, Any] = {}
    where = "[mcp].config_settings"
    if entry is not None:  # None: a confined lane gets no server, only the settings
        _set(doc, f"{mcp.config_key}.{server}", entry, "[mcp].config_key")
    for key, literal in mcp.config_settings.items():
        if key == mcp.config_key or key.startswith(mcp.config_key + "."):
            raise HomeConfigError(f"{where}: {key!r} is inside {mcp.config_key!r}, ddflow's table")
        _set(doc, key, scalar(literal), where)
    if route is not None:  # a route lane: [mcp].config_route, filled from the route
        for key, template in mcp.config_route.items():
            # only a setting that is nothing BUT an absent slot is left out (a keyless route's key
            # variable); one that also carries the endpoint falls to the "no value" refusal below
            if any(v is None and template == "{" + slot + "}" for slot, v in route.items()):
                continue
            value = template
            for slot, filled in route.items():
                if filled is not None:
                    value = value.replace("{" + slot + "}", filled)
            if "{" in value:
                raise HomeConfigError(
                    f"[mcp].config_route {key!r}: the route gives no value for {template!r}"
                )
            if key == mcp.config_key or key.startswith(mcp.config_key + "."):
                raise HomeConfigError(
                    f"[mcp].config_route: {key!r} is inside {mcp.config_key!r}, ddflow's table"
                )
            _set(doc, key, value, "[mcp].config_route")
    return doc


def render(fmt: str, doc: dict[str, Any], *, yaml: YAML.YamlIo | None = None) -> str:
    """``doc`` as text in ``fmt`` (yaml, toml or json)."""
    if fmt == "yaml":
        return (yaml or YAML.DEFAULT).dumps(doc)
    if fmt == "toml":
        return TOML.DEFAULT.dumps(doc)
    if fmt == "json":
        return json.dumps(doc, indent=2) + "\n"
    raise HomeConfigError(f"[mcp].config_format {fmt!r} is not yaml, toml or json")


def write(
    mcp: Any,
    base: Path,
    entry: dict[str, Any] | None,
    server: str = SERVER,
    route: dict[str, str | None] | None = None,
) -> Path:
    """Write the lane's home config under ``base`` (the lane's private files) and return the
    HOME DIRECTORY the agent is pointed at. 0700 directory, 0600 file, replaced atomically."""
    try:
        text = render(mcp.config_format, document(mcp, entry, server, route))
    except (ValueError, TypeError) as exc:  # YamlError and TomlError are ValueErrors
        raise HomeConfigError(
            f"the home config cannot be rendered as {mcp.config_format}: {exc}"
        ) from exc
    home = Path(base) / HOME_DIR
    target = home / mcp.config_file
    target.parent.mkdir(parents=True, exist_ok=True)
    down = home
    down.chmod(0o700)
    for part in target.parent.relative_to(home).parts:  # every directory down to the file
        down = down / part
        down.chmod(0o700)
    fsio.atomic_write(target, text, mode=0o600)
    return home
