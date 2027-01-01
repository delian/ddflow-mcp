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
import shlex
import sys
from importlib import import_module
from pathlib import Path
from typing import Any, NamedTuple

from ...adapters import fsio, proc
from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.digest import content_digest
from ...adapters.env import DEFAULT as ENV
from ...core import outcome as O
from ...core.events import SkewRefused, is_older
from ...infra.log import running_version
from .. import logblobs as LB
from .running import clear_started, live_runs

#: Set in the fresh process, which must not hand over again.
TAKING_UP = "DDFLOW_HANDOVER"
#: Seconds the fresh process may take to record a finished result.
RECORD_TIMEOUT_S = 1800
#: Seconds a lease renewal through a fresh process may take.
RENEW_TIMEOUT_S = 60
#: Tries of a fresh process that met a package half replaced, and the pause between two.
TRIES = 5
PAUSE_S = 3.0
_OUTCOMES = ("passed", "failed", "partial", "unavailable", "skipped")

__all__ = [
    "TAKING_UP",
    "KeptResult",
    "SkewRefused",
    "drop_result",
    "hand_over",
    "keep_result",
    "preload",
    "recorded_outcome",
    "renew_fresh",
    "result_pending",
    "taken_up_result",
]


class KeptResult(NamedTuple):
    result: str
    evidence: dict[str, Any]
    started_on: str
    started_at: str


def _stem(item: str, gate: str) -> str:
    return ".".join(re.sub(r"[^A-Za-z0-9_-]", "_", part) for part in (item, gate))


def _kept_file(repo: Path, item: str, gate: str, agent: str) -> Path:
    """One file per item, gate and agent. The digest keeps names apart that read alike."""
    mine = content_digest(f"{item}\0{gate}\0{agent}".encode())[:12]
    return Path(repo) / ".ddflow" / "local" / "handover" / f"{_stem(item, gate)}.{mine}.json"


def keep_result(repo: Path, item: str, gate: str, agent: str, kept: KeptResult) -> None:
    """Best effort: a result that cannot be kept is still recorded the usual way."""
    path = _kept_file(repo, item, gate, agent)
    named = {"item": item, "gate": gate, "agent": agent, "command": kept.evidence.get("command")}
    body = {**named, **kept._asdict(), "version": running_version()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fsio.replace_text(path, json.dumps(body, default=str), fsync=False)
    except (OSError, TypeError, ValueError):
        return


def drop_result(repo: Path, item: str, gate: str, agent: str) -> None:
    _kept_file(repo, item, gate, agent).unlink(missing_ok=True)


def result_pending(log, repo: Path, item: str, gate: str) -> bool:
    """Whether this process was started to record a kept result, or one will be taken up: the
    branch is then not synced first, which would make that result out of date."""
    return bool(ENV.get(TAKING_UP)) or taken_up_result(log, repo, item, gate) is not None


def recorded_outcome(log, item: str, gate: str, started_at: str, started_on: str) -> str:
    """The outcome the log holds for the run started at ``started_at`` on ``started_on``, ""
    when none: a refusal after it hit a follow-up write, and nothing is handed over or run
    again. Another run of the same agent and gate started on another tree."""
    said = ""
    for event in log.read_all():
        if event.subject != item or event.data.get("gate") != gate or event.ts < started_at:
            continue
        ran_on = LB.value(event.data.get("evidence") or {}, "started_tree_sha")
        if event.agent != log.agent_id or ran_on != started_on:
            continue
        kind = event.kind.removeprefix("gate.")
        if kind in _OUTCOMES:
            said = kind
    return said


def taken_up_result(log, repo: Path, item: str, gate: str) -> KeptResult | None:
    """The kept result of a run of this agent's that recorded its start and no outcome."""
    try:
        body = json.loads(_kept_file(repo, item, gate, log.agent_id).read_text(encoding="utf-8"))
        kept = KeptResult(**{name: body[name] for name in KeptResult._fields})
    except (ValueError, KeyError, TypeError):
        drop_result(repo, item, gate, log.agent_id)  # damaged: never taken for a result
        return None
    except OSError:
        return None
    words = (kept.result, kept.started_on, kept.started_at)
    if not isinstance(kept.evidence, dict) or not all(isinstance(w, str) for w in words):
        drop_result(repo, item, gate, log.agent_id)
        return None
    mine = [e for e in log.read_all() if e.subject == item and e.data.get("gate") == gate]
    started = max(
        (
            e.ts
            for e in mine
            if e.kind == "gate.started" and e.agent == log.agent_id and e.ts <= kept.started_at
        ),
        default="",
    )
    if not started:
        return None
    if any(e.kind.removeprefix("gate.") in _OUTCOMES and e.ts >= started for e in mine):
        drop_result(repo, item, gate, log.agent_id)  # settled since: the file is history
        return None
    return kept


def preload() -> None:
    """Load what a hand-over needs while the package is still the one this process runs: called
    before the command starts. At module level it closes an import cycle with the gates package."""
    import_module("ddflow.services.upgrade_notice")


def _newer_installed() -> str:
    installed = import_module("ddflow.services.upgrade_notice").installed_version()
    return installed if installed and is_older(running_version(), installed) else ""


def hand_over(repo: Path, item: str, gate: str, agent: str, refused: SkewRefused) -> O.Outcome:
    """Have a fresh process record the kept result, and answer what it answers."""
    kept = _kept_file(repo, item, gate, agent)
    for marker in live_runs(repo, item):  # this run is over: its successor is no twin
        if marker.gate == gate and marker.pid == proc.current_pid():
            clear_started(marker)
    again = shlex.join(["ddflow", "--repo", str(repo), "--agent", agent, "gate", "run", item, gate])
    if not _newer_installed() or ENV.get(TAKING_UP):
        why = (
            f"{refused}\nThe result of this run is kept in {kept}: nothing need be run again. "
            f"After upgrading ddflow, record it with `{again}`."
        )
        return O.refused("gate.run", why, id=item, gate=gate, outcome="", evidence={})
    child, data = _record_afresh(repo, item, gate, agent)
    if data is None:
        said = (child.stderr or "")[-2000:] or str(getattr(child, "error", ""))
        why = f"{refused}\nThe newer ddflow could not record the result kept in {kept}: {said}"
        return O.refused("gate.run", why, id=item, gate=gate, outcome="", evidence={})
    data.pop("schema", None)
    refusal = data.pop("refusal", None) or {}
    return O.Outcome(
        kind="gate.run",
        data=data or {"id": item, "gate": gate, "outcome": "", "evidence": {}},
        exit=child.returncode,
        reason=str(refusal.get("reason", "")),
    )


def _new_process(repo: Path, agent: str, words: list[str], timeout_s: int):
    """A new ddflow process of the package now installed, as ``agent``."""
    return proc.capture(
        [sys.executable, "-P", "-m", "ddflow", "--repo", str(repo), "--agent", agent, *words],
        timeout=timeout_s,
        env={**ENV.snapshot(), TAKING_UP: "1"},
        encoding="utf-8",
        errors="replace",
    )


def _record_afresh(repo: Path, item: str, gate: str, agent: str):
    """(the last try, its answer or None). A package half replaced answers nothing readable, or
    refuses as two versions at once: tried again a few times."""
    for left in range(TRIES - 1, -1, -1):
        child = _new_process(repo, agent, ["--json", "gate", "run", item, gate], RECORD_TIMEOUT_S)
        try:
            data = dict(json.loads(child.stdout))
        except (ValueError, TypeError):
            data = None
        half = data is None or (child.returncode == O.NOTHING and "two versions" in child.stdout)
        if not half or not left or getattr(child, "timed_out", False):
            break
        CLOCK.sleep(PAUSE_S)
    return child, data


def renew_fresh(repo: Path, item: str, agent: str) -> None:
    """Renew ``agent``'s lease on ``item`` through a newer ddflow, when one is installed."""
    if _newer_installed() and not ENV.get(TAKING_UP):
        _new_process(repo, agent, ["heartbeat", item], RENEW_TIMEOUT_S)
