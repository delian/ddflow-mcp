"""Best-effort local release after phase completion (`[flow].release_on_phase`, B175).

Both completion doors use this one service. It has no harness, forge or network dependency:
direct flows use the existing version cutter with ``push=False``; pull-request flows return a
structured skip. A cut failure is data in the successful phase-completion result, never an
exception that makes that completed phase look unfinished.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import Config
from ..infra.log import EventLog
from . import flow as FS


def release_after_phase(repo: Path, cfg: Config, log: EventLog) -> dict[str, Any]:
    """Return an optional ``release`` result without undoing a completed phase.

    ``{}`` preserves the exact result when the opt-in is off. Successful releases contain
    only the compact contract callers need: version, tag, commit and ``pushed: false``.
    """
    if not cfg.flow.release_on_phase:
        return {}
    if cfg.flow.integration == "pr":
        return {
            "release": {
                "skipped": (
                    "integration = 'pr': automatic phase releases are disabled because "
                    "version cut opens a release request; run `ddflow version cut` after "
                    "the operator agrees"
                ),
                "pushed": False,
            }
        }
    try:
        cut = FS.cut(repo, cfg, log, push=False)
    except Exception as exc:  # completion is durable already; report why no tag was cut
        return {"release": {"skipped": f"{type(exc).__name__}: {exc}", "pushed": False}}
    if not cut.ok:
        return {
            "release": {
                "skipped": cut.reason or "nothing was cut",
                "pushed": False,
            }
        }
    return {
        "release": {
            "version": cut.version,
            "tag": cut.tag,
            "sha": cut.sha,
            "pushed": False,
        }
    }
