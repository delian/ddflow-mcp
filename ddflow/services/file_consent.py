"""Consent to write a file ddflow shares with other tools, once per kind of file.

`.claude/settings.json`, `.mcp.json`, `AGENTS.md` and the other agents' files belong to the
project, not to ddflow. The operator's rule (D-adapters-answers-2, Q4e44982571) is: ask at the
FIRST write and accept what is there. So for a file that holds nothing of ddflow's yet:

* a person who runs the installing command has consented, and that is recorded in
  `[adapters].managed_files_consent` under the file's name;
* an agent is refused before anything is written, and told how to ask the operator;
* a kind recorded as `false` is refused for everybody until a person changes it.

A file that already holds an entry of ddflow's was consented to when it was put there, so a
refresh, an upgrade and a second `adopt` go on as before. Files that are ddflow's alone (its
documents, its commands, everything under `.ddflow/`) are not shared and not asked about.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from ..adapters.toml import DEFAULT as TOML
from ..config import Config
from ..core.digest import content_digest
from . import claudehooks as CH
from . import configwrite as CW
from . import harnessreg as HR
from . import hookwriters as HW
from .adapters import managed_files_consented
from .adopt import AGENT_TARGETS, NATIVE_RULES, adopted_agents, has_been_adopted
from .adopt._aider import _aider_lists_agents_md
from .adopt._docs import _wants_claude_pointer
from .adopt._rules import RULES_FILES
from .adopt._scaffold import CONSENT_KEY, consents_in, consents_literal
from .adopt._targets import FORM_AIDER
from .adopt._upsert import _begin_lines
from .identity import agent_marker
from .mcpconfig import (
    SHAPE_COPILOT,
    SHAPE_MCP_DOT_SERVERS,
    SHAPE_MCP_SERVERS,
    SHAPE_OPENCODE,
    SHAPE_SERVERS,
    get_servers,
)

#: The setting that records the consent.
KEY = CONSENT_KEY
#: The JSON layouts agents keep their servers in.
_SHAPES = (
    SHAPE_MCP_SERVERS,
    SHAPE_COPILOT,
    SHAPE_SERVERS,
    SHAPE_MCP_DOT_SERVERS,
    SHAPE_OPENCODE,
)


def kind(rel: str) -> str:
    """The kind a file is consented to under: its name (`settings.json`, `.mcp.json`)."""
    return Path(rel).name


def _own(rel: str) -> bool:
    """A file that is ddflow's alone: in `.ddflow/`, or in a file or directory named after it."""
    return any(p == ".ddflow" or p.split(".")[0] == "ddflow" for p in Path(rel).parts)


def hook_files(ids: Iterable[str]) -> list[str]:
    """The settings files `hooks install` writes for these agents."""
    found = [HR.get(i) for i in ids]
    return [s.file for h in found if h is not None for s in HW.specs(h)[:1]]


def mcp_files(ids: Iterable[str]) -> list[str]:
    """The files these agents' MCP servers are registered in."""
    return [t.config for i in ids if (t := AGENT_TARGETS.get(i)) and t.config]


def approval_files(ids: Iterable[str]) -> list[str]:
    """The files these agents keep the list of approved project servers in."""
    found = [HR.get(i) for i in ids]
    return [h.mcp.approve_file for h in found if h and h.mcp and h.mcp.approve_file]


def rules_files(root: Path, ids: Iterable[str]) -> list[str]:
    """The instruction files these agents read, `CLAUDE.md` only where it is used."""
    ids = list(ids)
    main, pointer = RULES_FILES
    common = [main, *([pointer] if _wants_claude_pointer(root / pointer, ids) else [])]
    return common + [NATIVE_RULES[i].path for i in ids if i in NATIVE_RULES]


def adopt_files(root: Path, ids: Iterable[str], *, hooks: bool = True) -> list[str]:
    """Every file `adopt` writes for these agents that another tool may write too; none when it
    does not know one of them, for then it refuses before it writes."""
    ids = list(ids)
    if any(i not in AGENT_TARGETS for i in ids):
        return []
    return rules_files(root, ids) + mcp_files(ids) + (hook_files(ids) if hooks else [])


def refresh_files(root: Path, docs_dir: str, skip: Iterable[str]) -> list[str]:
    """What `adopt --refresh-docs` writes: the instruction files of the adopted agents,
    none in a project it refuses because ddflow was never adopted there."""
    if not has_been_adopted(root, docs_dir=docs_dir):
        return []
    off = set(skip)
    return rules_files(root, [a for a in adopted_agents(root, docs_dir=docs_dir) if a not in off])


@cache
def shared_files() -> frozenset[str]:
    """Every shared file ddflow knows how to write, over all agents."""
    ids = HR.ids()
    native = [r.path for r in NATIVE_RULES.values()]
    every = [*RULES_FILES, *native, *mcp_files(ids), *hook_files(ids), *approval_files(ids)]
    return frozenset(r for r in every if not _own(r))


@cache
def _markers() -> frozenset[str]:
    return frozenset(s.marker for i in HR.ids() if (h := HR.get(i)) for s in HW.specs(h))


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict | list):
        for v in node.values() if isinstance(node, dict) else node:
            yield from _strings(v)


def _entry(data: dict[str, Any]) -> bool:
    """Is a `ddflow` server registered in ``data``, in the place an agent reads its servers from,
    or approved in the list it keeps? The name anywhere else is the project's own text."""
    toml = data.get("mcp_servers")
    if isinstance(toml, dict) and "ddflow" in toml:
        return True
    if any("ddflow" in get_servers(data, shape) for shape in _SHAPES):
        return True
    lists = [data.get(k) for k in _approve_keys()]
    return any(isinstance(a, list) and "ddflow" in a for a in lists)


@cache
def _approve_keys() -> frozenset[str]:
    found = (HR.get(i) for i in HR.ids())
    return frozenset(h.mcp.approve_key for h in found if h and h.mcp and h.mcp.approve_key)


def holds_ours(path: Path) -> bool:
    """Does the file hold an entry ddflow wrote: its block, its server or one of its hooks?

    A file that cannot be read or parsed holds none that can be told, so it is asked about;
    a mention of ddflow in the project's own text or permissions is not an entry."""
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix not in (".json", ".toml"):
            return _begin_lines(text) > 0 or (
                path.name in _reads_lists() and _aider_lists_agents_md(text)
            )
        data = TOML.loads(text) if path.suffix == ".toml" else json.loads(text)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    return _entry(data) or any(
        CH._ours({"command": s}, m) for s in _strings(data.get("hooks")) for m in _markers()
    )


def _reads_lists() -> set[str]:
    """The files that name the instructions to read instead of holding them."""
    return {kind(r.path) for r in NATIVE_RULES.values() if r.form == FORM_AIDER}


def _digest(path: Path) -> str:
    try:
        return content_digest(path.read_bytes().decode("utf-8", "surrogateescape"))
    except OSError:
        return ""


@dataclass
class Consent:
    """What one command is about to write for the first time, and why it may not (``why``)."""

    repo: Path
    root: Path
    agent: str = ""
    why: str = ""
    #: file -> digest before the command ran
    before: dict[str, str] = field(default_factory=dict)

    def record(self) -> list[str]:
        """Record the consent the person gave by running the command, for the files it did
        write; the line that says so, or the one that says it could not be recorded."""
        new = {kind(r) for r, d in self.before.items() if _digest(self.root / r) != d}
        granted = _granted(self.root)
        if self.why or not new - {k for k, v in granted.items() if v}:
            return []
        literal = consents_literal({**granted, **dict.fromkeys(new, True)})
        res = CW.apply_edit(
            self.repo,
            CW.SetPairs([(KEY, CW.Spelled(literal))]),
            person=True,
            agent=self.agent,
            tree=self.root,
        )
        names = ", ".join(sorted(new))
        if res.error:
            return [f"consent to write {names} NOT recorded: {res.error}"]
        return [f"recorded your consent to write {names} ([{KEY.replace('.', '].', 1)})"]


def consent_in_copy(copy: Path) -> None:
    """Give every consent nobody refused in ``copy``, a throwaway clone of a project: a rehearsal
    of what happens once the operator has said yes. Never call it on a project somebody uses."""
    have = _granted(copy)
    every = {kind(r): True for r in shared_files()}
    res = CW.apply_edit(
        copy,
        CW.SetPairs([(KEY, CW.Spelled(consents_literal({**every, **have})))]),
        person=True,
    )
    if res.error:
        raise ValueError(res.error)


def _granted(root: Path) -> dict[str, bool]:
    """The consents in ``root``'s own committed file: what a new one is added to, so another
    layer's answers (this machine's, an organisation's) are not copied into it."""
    return consents_in(CW.config_file(root))


def begin(
    repo: Path, root: Path, files: Iterable[str], agent: str, cfg: Config | None = None
) -> Consent:
    """Judge the shared ``files`` a command would write in the checkout ``root``.

    Call it before the first write, stop on ``.why`` with nothing written, and call
    `Consent.record` when the command is done."""
    todo = [r for r in dict.fromkeys(files) if r in shared_files() and not holds_ours(root / r)]
    if not todo:
        return Consent(repo, root)
    cfg = cfg or Config.load(root)
    said = cfg.adapters.managed_files_consent
    if no := [r for r in todo if said.get(kind(r)) is False]:
        names = ", ".join(no)
        return Consent(
            repo,
            root,
            why=f"[adapters].managed_files_consent says ddflow may not write {names}; nothing was "
            f"written. The operator allows it with `ddflow config --set {KEY}`",
        )
    ask = [r for r in todo if not managed_files_consented(cfg, kind(r))]
    if ask and agent_marker(agent):
        want = consents_literal({**_granted(root), **{kind(r): True for r in ask}})
        return Consent(
            repo,
            root,
            why=f"ddflow has not written these shared files here before: {', '.join(ask)}. That "
            "needs the operator's consent, once per kind of file; none of them was written. Ask with "
            f"`ddflow config --set {KEY} '{want}' --approval request` (MCP: `ddflow_configure`), "
            "repeat it with the approval id once they have answered, then run this one again. If "
            "the operator runs this command themselves, that is their consent",
        )
    return Consent(repo, root, agent, before={r: _digest(root / r) for r in ask})
