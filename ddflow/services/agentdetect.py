"""Tell which coding agent connected: one resolver over every signal ddflow gets.

Signals, each mapped through the descriptors' ``[detect]`` tables (`harnessv2.Detect`):

* ``hook``    the ``--harness <id>`` a hook command was installed with (the agent itself said so);
* ``client``  the MCP ``clientInfo.name`` (an exact name or a glob such as ``grok-shell-*``);
* ``env``     a variable only that agent sets (``[detect] env``) or its session variable (``[env]``);
* ``process`` a command name in the server's ancestry (``[detect] process_names``).

The answer is ``(descriptor id, version, confidence)``. A signal that fits two descriptors names
nobody (a host that runs several agents shares one ``clientInfo``); signals that disagree lower the
confidence to ``low`` and keep the loser in ``conflict``, except that corroborating non-process
signals stay ``high`` over a conflicting process-only signal (the server's ancestry may be its
host, not the client). A client no descriptor names is the ``generic`` agent: MCP only, so the
ladder is ``first-call``, ``mcp-text``, ``instruction text``.

What is recorded is an OBSERVATION. It is never proof that the agent is onboarded: that is
`onboard verify`'s to say."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..infra import fsio
from . import harnessreg as HR

GENERIC = "generic"
#: What an agent that speaks only MCP can be given (`adding-a-harness.md`, the ladder).
GENERIC_LADDER = ("first-call", "mcp-text", "instruction text")
#: Strongest first: also the order that settles a disagreement.
SOURCES = ("hook", "client", "env", "process")
SEEN_FILE = "agents_seen.jsonl"
_PEERS = 2  # a signal that fits this many descriptors or more names nobody


@dataclass(frozen=True)
class Detection:
    id: str  #: a descriptor id, or GENERIC
    version: str  #: the client's version when the client signal named this agent, else ""
    confidence: str  #: certain | high | medium | low | none
    sources: tuple[str, ...]  #: the signals that named `id`
    client: str = ""  #: clientInfo.name as sent
    conflict: tuple[str, ...] = ()  #: other descriptor ids another signal named
    ladder: tuple[str, ...] = ()  #: GENERIC_LADDER for the generic agent, else ()

    @property
    def known(self) -> bool:
        return self.id != GENERIC


def _client_ids(name: str, descriptors: Iterable[Any]) -> set[str]:
    low = name.strip().lower()
    if not low:
        return set()
    return {
        h.id
        for h in descriptors
        if h.detect and any(fnmatch.fnmatchcase(low, pat.lower()) for pat in h.detect.client_names)
    }


def _env_ids(environ: Mapping[str, str], descriptors: Iterable[Any]) -> set[str]:
    out = set()
    for h in descriptors:
        marks = (h.detect.env if h.detect else ()) + (h.env.session_id if h.env else ())
        if any(environ.get(var, "").strip() for var in marks):
            out.add(h.id)
    return out


def _process_ids(names: Iterable[str], descriptors: Iterable[Any]) -> set[str]:
    have = {n.lower() for n in names if n}
    return {
        h.id
        for h in descriptors
        if h.detect and any(p.lower() in have for p in h.detect.process_names)
    }


def resolve(
    *,
    client: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    processes: Iterable[str] = (),
    hook: str = "",
    descriptors: Iterable[Any] | None = None,
) -> Detection:
    """The agent the signals name. Pure: every signal is an argument."""
    ds = list(HR.load() if descriptors is None else descriptors)
    info = client or {}
    name = str(info.get("name", ""))
    named: dict[str, set[str]] = {
        "hook": {hook} if hook and any(h.id == hook for h in ds) else set(),
        "client": _client_ids(name, ds),
        "env": _env_ids(environ or {}, ds),
        "process": _process_ids(processes, ds),
    }
    votes: dict[str, list[str]] = {}
    for src in SOURCES:
        ids = named[src]
        if 0 < len(ids) < _PEERS:
            votes.setdefault(next(iter(ids)), []).append(src)
    if not votes:
        return Detection(GENERIC, "", "none", (), name, (), GENERIC_LADDER)
    # the id whose strongest signal ranks first, then the one with more signals
    ranked = sorted(votes, key=lambda i: (SOURCES.index(votes[i][0]), -len(votes[i])))
    won = ranked[0]
    srcs = tuple(votes[won])
    if len(ranked) > 1:
        direct = len({"hook", "client", "env"}.intersection(srcs)) > 1
        process_only_conflicts = all(set(votes[i]) == {"process"} for i in ranked[1:])
        conf = "high" if direct and process_only_conflicts else "low"
    elif "hook" in srcs:
        conf = "certain"
    elif len(srcs) > 1:
        conf = "high"
    else:
        conf = "low" if srcs == ("process",) else "medium"
    version = str(info.get("version", ""))[:200] if "client" in srcs else ""
    return Detection(won, version, conf, srcs, name, tuple(ranked[1:]))


def ancestry_names(pid: int, depth: int, proc: Path = Path("/proc")) -> list[str]:
    """Command names of `pid` and up to `depth` ancestors: each one's comm and the base names
    of its first two argv words (a Node script shows as `node`, its argv[1] names it).
    Empty where /proc is not there. Best effort: a process that vanishes ends the walk."""
    names: list[str] = []
    for _ in range(max(0, depth)):
        if pid <= 1:
            break
        try:
            stat = (proc / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
            argv = (proc / str(pid) / "cmdline").read_bytes().split(b"\0")[:2]
        except OSError:
            break
        head, _, tail = stat.rpartition(")")  # the comm may hold spaces and parentheses
        names.append(head.partition("(")[2])
        names += [Path(a.decode("utf-8", "replace")).name for a in argv if a]
        fields = tail.split()
        try:
            pid = int(fields[1])  # state, ppid, ...
        except (IndexError, ValueError):
            break
    return names


def observe(repo: Path, det: Detection, *, max_rows: int) -> bool:
    """Append `det` to `.ddflow/local/agents_seen.jsonl` once per distinct row, keeping at most
    `max_rows`. True when a row was added. An observation only: nothing else is written."""
    local = repo / ".ddflow" / "local"
    if max_rows < 1 or not (repo / ".ddflow").is_dir():
        return False
    row = {k: v for k, v in asdict(det).items() if k != "ladder"}
    row["sources"] = list(det.sources)
    row["conflict"] = list(det.conflict)
    line = json.dumps(row, sort_keys=True)
    path = local / SEEN_FILE
    local.mkdir(parents=True, exist_ok=True)
    with fsio.file_lock(fsio.lock_path_for(path), 5.0):
        rows = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        if line in rows:
            return False
        if len(rows) < max_rows:
            fsio.append_line(path, line)
        else:  # at the cap: drop the oldest rows to make room
            fsio.atomic_write(path, "\n".join([*rows, line][-max_rows:]) + "\n")
    return True


def seen(repo: Path) -> list[dict[str, Any]]:
    """The recorded observations, oldest first (an unreadable line is skipped)."""
    path = repo / ".ddflow" / "local" / SEEN_FILE
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out
