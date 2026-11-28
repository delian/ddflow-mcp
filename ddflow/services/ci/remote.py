"""Best-effort GitHub Actions evidence for the exact head of a main branch.

The remote check is read-only and bounded by the existing watch timeout. A missing CLI,
non-GitHub remote, offline answer, malformed payload, or unfinished run yields no evidence:
local main-state evaluation then retains its usual green/red/unknown answer.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...adapters import proc as P
from ...config import Config
from ...infra import forge as FG
from .types import Check, Result

#: How the check id of a remote run starts: what tells it from a local check (`api.main_state`).
REMOTE_CHECK = "github "
_FIELDS = "databaseId,workflowDatabaseId,workflowName,headSha,status,conclusion,updatedAt,url"
_LIMIT = 50
_FAILURES = {"failure", "timed_out", "startup_failure", "action_required"}


def _latest_completed(rows: list[dict[str, Any]], head: str) -> list[dict[str, Any]]:
    """Newest completed run per workflow of ``head`` (an in-progress rerun cannot hide red),
    by name. A workflow is told by its id, not its display name, which two workflow files may
    share; a row with no id is collapsed with no other, so it never hides a failure."""
    latest: dict[tuple, dict[str, Any]] = {}
    for at, row in enumerate(rows):
        if row.get("headSha") != head or row.get("status") != "completed":
            continue
        name = str(row.get("workflowName") or "")
        if not name:
            continue
        workflow = row.get("workflowDatabaseId")
        key = (name, 0, workflow) if type(workflow) is int else (name, 1, at)
        previous = latest.get(key)
        if previous is None or (
            str(row.get("updatedAt") or ""),
            int(row.get("databaseId") or 0),
        ) > (str(previous.get("updatedAt") or ""), int(previous.get("databaseId") or 0)):
            latest[key] = row
    return [row for _key, row in sorted(latest.items())]


def _rows(done: Any) -> list[dict[str, Any]]:
    """The workflow rows of a successful gh answer, or none when it is not valid evidence."""
    if getattr(done, "returncode", None) != 0:
        return []
    try:
        rows = json.loads(getattr(done, "stdout", "") or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return []
    if not all(type(row.get("databaseId", 0)) is int for row in rows):
        return []
    return rows


def _check_id(row: dict[str, Any]) -> str:
    """The workflow's name and, when gh gives one, its id: a bug is filed per check id, and two
    workflow files may share a name."""
    name = f"{REMOTE_CHECK}{row.get('workflowName')}"
    workflow = row.get("workflowDatabaseId")
    return f"{name} [{workflow}]" if type(workflow) is int else name


def _result(rows: list[dict[str, Any]], head: str) -> Result | None:
    latest = _latest_completed(rows, head)
    if not latest:
        return None
    failed = any(row.get("conclusion") in _FAILURES for row in latest)
    # A completed failure stays red during a rerun; otherwise pending work is no verdict.
    if not failed and any(
        row.get("headSha") == head and row.get("status") != "completed" for row in rows
    ):
        return None
    checks = [
        Check(
            _check_id(row),
            row.get("conclusion") not in _FAILURES,
            str(row.get("url") or ""),
        )
        for row in latest
    ]
    if failed:
        return Result("failed", checks=checks, sha=head)
    if all(row.get("conclusion") == "success" for row in latest):
        return Result("passed", checks=checks, sha=head)
    return None


def remote_result(
    repo: Path,
    cfg: Config,
    *,
    head: str,
    branch: str,
    fetch: Callable[..., Any] | None = None,
) -> Result | None:
    """The latest completed GitHub workflow results for ``head``, or None when unavailable."""
    if not head:
        return None
    if fetch is None:
        try:
            forge = FG.detect(repo, cfg)
        except FG.ForgeUnavailable:
            return None
        if forge.name != FG.GITHUB:
            return None
        fetch = P.capture
    done = fetch(
        [
            "gh", "run", "list", "--branch", branch, "--event", "push",
            "--limit", str(_LIMIT), "--json", _FIELDS,
        ],
        cwd=repo,
        timeout=max(1, int(cfg.watch.timeout_s)),
    )  # fmt: skip
    return _result(_rows(done), head)
