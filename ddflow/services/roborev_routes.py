"""The routes roborev is CONFIGURED to review through, and whether a review used one (B7165b5870f).

`roborev review --agent X --model Y` sends the diff wherever X and Y lead, whatever the
repository says. A lane whose configured model was its author's own did that with a hosted model
nobody had named, and its gate passed. So a roborev review clears a gate only when what ran is
named by a configuration: the primary checkout's ``.roborev.toml`` (the item's own copy where the
primary has none, never an edit of it beside one) or the ``config.toml`` of roborev's store. Every
``agent``/``model`` key counts (backups, per-level and per-job ones too), so the person adds a
route by naming it in either file.

``problem`` answers "" or why it is not configured. A configuration that cannot be read is a
problem (could not tell is never a pass). With no configuration naming an agent there is no
configured route, so nothing is cleared: name one (`agent` in ``.roborev.toml``).
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..adapters import env as ENV
from ..infra import tomlcfg
from ..infra import worktree as W

REPO_FILE = ".roborev.toml"
STORE_VAR = "ROBOREV_DATA_DIR"
_KEY = re.compile(r"(?:^|_)(agent|model)(?:_[a-z]+)?s?$")
_SHELL_ENDS = {"&&", "||", ";", "|", "&"}


def _agent(name: str) -> str:
    return name.strip().lower().removesuffix("-code")  # roborev takes the short name too


@dataclass
class Routes:
    agents: set[str] = field(default_factory=set)
    models: set[str] = field(default_factory=set)
    first: set[str] = field(default_factory=set)  #: the models no key calls a backup: asked first
    first_agents: set[str] = field(default_factory=set)  #: the agents no key calls a backup
    unread: str = ""  #: why a configuration that exists could not be read

    def shown(self) -> str:
        said = [
            f"{name}: {', '.join(sorted(values))}"
            for name, values in (("agents", self.agents), ("models", self.models))
            if values
        ]
        return "; ".join(said) or "none"


def _named(table: Any) -> Iterator[tuple[str, str, bool]]:
    """(agent|model, value, whether the key calls it a backup) of every such key, at any depth."""
    if isinstance(table, list):
        for row in table:
            yield from _named(row)
    if not isinstance(table, dict):
        return
    for key, value in table.items():
        found = _KEY.search(key)
        if found and isinstance(value, str | list):
            for one in [value] if isinstance(value, str) else value:
                if isinstance(one, str) and one.strip():
                    yield found.group(1), one.strip(), "backup" in key
        else:
            yield from _named(value)


def _files(where: Path) -> list[Path]:
    primary = W.repo_root(where) / REPO_FILE
    repo = primary if primary.is_file() else where / REPO_FILE
    store = ENV.DEFAULT.get(STORE_VAR) or ""
    if not store:
        home = ENV.DEFAULT.get("HOME") or ""
        store = str(Path(home) / ".roborev") if home else ""
    return [repo, *([Path(store) / "config.toml"] if store else [])]


def configured(where: Path) -> Routes:
    out = Routes()
    for path in _files(where):
        if not path.is_file():
            continue
        try:
            table = tomlcfg.read_toml(path)
        except (OSError, ValueError) as e:
            out.unread = f"{path.name} could not be read ({type(e).__name__})"
            continue
        named: dict[str, set[str]] = {"agent": set(), "model": set()}  # this file's, no backup
        for kind, value, backup in _named(table):
            one = _agent(value) if kind == "agent" else value.lower()
            (out.agents if kind == "agent" else out.models).add(one)
            if not backup:
                named[kind].add(one)
        # the repository's file is read first, and what it names overrides the store's default
        out.first = out.first or named["model"]
        out.first_agents = out.first_agents or named["agent"]
    return out


def overrides(command: str) -> tuple[bool, str, str]:
    """(runs roborev, agent, model): what a command line passes to `roborev` itself, "" for
    each it does not."""
    try:
        words = shlex.split(command)
    except ValueError:
        return False, "", ""
    found = {"--agent": "", "--model": ""}
    runs, inside, flag = False, False, ""
    for word in words:
        if flag:
            found[flag], flag = word, ""
        elif Path(word).name == "roborev":
            runs = inside = True
        elif word in _SHELL_ENDS:
            inside = False
        elif inside:
            name, eq, value = word.partition("=")
            if name in found:
                if eq:
                    found[name] = value
                else:
                    flag = name
    return runs, found["--agent"], found["--model"]


def unconfigured(where: Path) -> str:
    """Why no roborev review can be told to be through a configured route, "" when one can:
    what a record with no job to judge (no reviewed sha) is held to."""
    routes = configured(where)
    if routes.unread:
        return f"the roborev configuration {routes.unread}, so the route is unchecked"
    return (
        "" if routes.agents else "no configuration names a roborev agent, so no route is configured"
    )


def problem(where: Path, agent: str, model: str, *, model_asked: bool = False) -> str:
    """Why a review by ``agent``/``model`` is not through a configured route, "" when it is.

    The agent must be named by a configuration: a job record does not say whether it was asked
    for. The model must be named when a configuration names any model, or when it was passed on
    the command line (``model_asked``); otherwise it is the named agent's own default."""
    if not (agent or model):
        return ""
    routes = configured(where)
    if routes.unread:
        return f"the roborev configuration {routes.unread}, so the route is unchecked"
    judged = bool(model) and (model_asked or bool(routes.models))
    if not (agent and _agent(agent) not in routes.agents) and not (
        judged and model.lower() not in routes.models
    ):
        return ""
    ran = "/".join(x for x in (agent, model) if x)
    return f"roborev ran through {ran}, a route no configuration names ({routes.shown()})"
