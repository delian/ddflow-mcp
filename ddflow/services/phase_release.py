"""Best-effort local release after phase completion (`[flow].release_on_phase`, B175).

Both completion doors use this one service. It has no harness, forge or network dependency:
direct flows use the existing version cutter with ``push=False``; pull-request flows return a
structured skip. An operational cut failure (I/O, git or decode) is data in the successful
phase-completion result; a cut programming error propagates. Neither undoes the completion
recorded before the cut runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import Config
from ..infra.log import EventLog
from . import flow as FS


def _local_action(phase_id: str) -> dict[str, Any]:
    """A filesystem-less server's bounded fallback for its local coding agent."""
    return {
        "schema": "agent_action@1",
        "trust": "agent_reported",
        "argv": ["ddflow", "version", "cut"],
        "cwd": "the local checkout of this project (not the remote server)",
        "expect": "a local annotated version tag and its version, tag and sha; no push",
        "record": {
            "call": {
                "tool": "ddflow_session",
                "arguments": {
                    "action": "note",
                    "item": phase_id,
                    "text": (
                        "agent_reported: local phase release; paste version/tag/sha from "
                        "`ddflow version cut`; pushed:false"
                    ),
                },
            }
        },
    }


def release_after_phase(repo: Path, cfg: Config, log: EventLog, phase_id: str) -> dict[str, Any]:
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
    except (OSError, RuntimeError, UnicodeError) as exc:  # report nonfatal cut failures
        return {
            "release": {
                "skipped": f"{type(exc).__name__}: {exc}",
                "pushed": False,
                "local_action": _local_action(phase_id),
            }
        }
    if not cut.ok:
        return {
            "release": {
                "skipped": cut.reason or "nothing was cut",
                "pushed": False,
                **({} if cut.nothing else {"local_action": _local_action(phase_id)}),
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
