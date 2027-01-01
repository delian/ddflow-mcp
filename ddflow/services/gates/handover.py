"""A finished gate result that this process may no longer write is handed to a newer one.

B-ci-result-lost-on-version-bump-mid-run: main takes a newer ddflow while a command runs, the log
is stamped by it, and the `gate run` process -- which holds the code it started with -- is rightly
refused. The guard stays as it is. The result is kept in a local file as soon as the command ends;
a refused writer starts a fresh process of the ddflow now installed, which takes the result up
instead of running the command and records it as its own.

A file alone proves nothing: it is taken up only when the log holds this agent's `gate.started` for
the run and no outcome since.

Ports and adapters: processes, files and the environment through `adapters`. What is needed after
the command is imported with this module, before it runs, so that replacing the package cannot
break it."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, NamedTuple

from ...adapters import env, fsio, proc
from ...core import outcome as O
from ...core.events import SkewRefused, is_older
from ...infra.log import running_version
from .. import upgrade_notice as UN
from . import running as RUN

#: Set in the fresh process, which must not hand over again.
TAKING_UP = "DDFLOW_HANDOVER"
#: Seconds the fresh process may take to record a finished result.
RECORD_TIMEOUT_S = 1800

__all__ = [
    "RECORD_TIMEOUT_S",
    "TAKING_UP",
    "Kept",
    "SkewRefused",
    "drop",
    "hand_over",
    "keep",
    "taken_up",
]


class Kept(NamedTuple):
    result: str
    evidence: dict[str, Any]
    started_on: str
    started_at: str


def _file(repo: Path, item: str, gate: str, agent: str) -> Path:
    name = ".".join(re.sub(r"[^A-Za-z0-9_-]", "_", part) for part in (item, gate, agent))
    return Path(repo) / ".ddflow" / "local" / "handover" / f"{name}.json"


def keep(repo: Path, item: str, gate: str, agent: str, kept: Kept) -> None:
    """Best effort: a result that cannot be kept is still recorded the usual way."""
    path = _file(repo, item, gate, agent)
    body = {**kept._asdict(), "version": running_version()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fsio.replace_text(path, json.dumps(body, default=str), fsync=False)
    except (OSError, TypeError, ValueError):
        return


def drop(repo: Path, item: str, gate: str, agent: str) -> None:
    _file(repo, item, gate, agent).unlink(missing_ok=True)


def taken_up(log, repo: Path, item: str, gate: str) -> Kept | None:
    """The kept result of a run of this agent's that recorded its start and no outcome."""
    try:
        body = json.loads(_file(repo, item, gate, log.agent_id).read_text("utf-8"))
        kept = Kept(**{name: body[name] for name in Kept._fields})
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(kept.evidence, dict):
        return None
    started = False
    for event in log.read_all():
        if event.subject != item or event.data.get("gate") != gate:
            continue
        if event.kind != "gate.started" and event.ts >= kept.started_at:
            return None
        started = started or (
            event.kind == "gate.started"
            and event.agent == log.agent_id
            and event.ts <= kept.started_at
        )
    return kept if started else None


def _newer_installed() -> str:
    installed = UN.installed_version()
    return installed if installed and is_older(running_version(), installed) else ""


def hand_over(repo: Path, item: str, gate: str, agent: str, refused: SkewRefused) -> O.Outcome:
    """Have a fresh process record the kept result, and answer what it answers."""
    kept = _file(repo, item, gate, agent)
    for marker in RUN.live_runs(repo, item):  # this run is over: its successor is no twin
        if marker.gate == gate and marker.pid == proc.current_pid():
            RUN.clear_started(marker)
    again = f"ddflow --agent {agent} gate run {item} {gate}"
    if not _newer_installed() or env.SystemEnv().get(TAKING_UP):
        why = (
            f"{refused}\nThe result of this run is kept in {kept}: nothing need be run again. "
            f"After upgrading ddflow, record it with `{again}`."
        )
        return O.refused("gate.run", why, id=item, gate=gate, outcome="", evidence={})
    words = ["--repo", str(repo), "--agent", agent, "--json", "gate", "run", item, gate]
    child = proc.run(
        [sys.executable, "-P", "-m", "ddflow", *words],
        env={**env.SystemEnv().snapshot(), TAKING_UP: "1"},
        capture_output=True,
        text=True,
        timeout=RECORD_TIMEOUT_S,
    )
    try:
        data = dict(json.loads(child.stdout))
    except (ValueError, TypeError):
        why = f"{refused}\nThe newer ddflow could not record the result kept in {kept}: {child.stderr[-2000:]}"
        return O.refused("gate.run", why, id=item, gate=gate, outcome="", evidence={})
    data.pop("schema", None)
    refusal = data.pop("refusal", None) or {}
    return O.Outcome(
        kind="gate.run",
        data=data or {"id": item, "gate": gate, "outcome": "", "evidence": {}},
        exit=child.returncode,
        reason=str(refusal.get("reason", "")),
    )
