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

_FIELDS = "databaseId,workflowName,headSha,status,conclusion,updatedAt,url"
_LIMIT = 50
_FAILURES = {"failure", "timed_out", "startup_failure", "action_required"}


def _latest_completed(rows: list[dict[str, Any]], head: str) -> dict[str, dict[str, Any]]:
    """Newest completed run per workflow of ``head`` (an in-progress rerun cannot hide red)."""
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("headSha") != head or row.get("status") != "completed":
            continue
        name = str(row.get("workflowName") or "")
        if not name:
            continue
        previous = latest.get(name)
        if previous is None or (
            str(row.get("updatedAt") or ""),
            int(row.get("databaseId") or 0),
        ) > (str(previous.get("updatedAt") or ""), int(previous.get("databaseId") or 0)):
            latest[name] = row
    return latest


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


def _result(rows: list[dict[str, Any]], head: str) -> Result | None:
    latest = _latest_completed(rows, head)
    if not latest:
        return None
    failed = any(row.get("conclusion") in _FAILURES for row in latest.values())
    # A completed failure stays red during a rerun; otherwise pending work is no verdict.
    if not failed and any(
        row.get("headSha") == head and row.get("status") != "completed" for row in rows
    ):
        return None
    checks = [
        Check(
            f"github {name}",
            row.get("conclusion") not in _FAILURES,
            str(row.get("url") or ""),
        )
        for name, row in sorted(latest.items())
    ]
    if failed:
        return Result("failed", checks=checks, sha=head)
    if all(row.get("conclusion") == "success" for row in latest.values()):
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
