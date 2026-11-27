"""GitHub check runs, reviews and a check's log, for `GitHub` (CS-forge-checks-read).

Kept apart from `ddflow.adapters.forge_github` so that module stays under the 20 KB
ceiling. Every call goes through the ``run`` the adapter hands in -- ``gh api`` with the
operator's own login, no token held here -- so a test scripts the CLI in one place.

Documented REST shapes only: ``repos/{o}/{r}/commits/{sha}/check-runs`` (one page of
`PAGE` rows), ``repos/{o}/{r}/check-runs/{id}``, ``repos/{o}/{r}/actions/jobs/{id}/logs``
(an Actions check run's id is its job's id; any other app's check has no such log, and
its own output text is the log) and ``repos/{o}/{r}/pulls/{n}/reviews``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .forge import FEEDBACK_MAX, THREAD_BODY_MAX, CheckRow, ReviewRow, _json, tail

#: Rows one call reads: GitHub's largest page. A request with more checks than this is
#: read as its first page (said by the service, which counts what it got).
PAGE = 100
CHECK_RUN = "check-run:"

Run = Callable[[list[str]], Any]


def _text(output: dict[str, Any] | None) -> str:
    out = output or {}
    parts = [str(out.get("summary") or "").strip(), str(out.get("text") or "").strip()]
    return "\n\n".join(p for p in parts if p)


def check_row(c: dict[str, Any]) -> CheckRow:
    status = str(c.get("status") or "").lower()
    return CheckRow(
        name=str(c.get("name") or ""),
        status=status,
        conclusion=str(c.get("conclusion") or "").lower() if status == "completed" else "",
        title=str((c.get("output") or {}).get("title") or ""),
        text=tail(_text(c.get("output")), FEEDBACK_MAX),
        app_login=str((c.get("app") or {}).get("slug") or ""),
        log_ref=f"{CHECK_RUN}{c.get('id')}" if c.get("id") is not None else "",
    )


def checks(run: Run, number: int) -> list[CheckRow]:
    head = _json(
        run(["gh", "pr", "view", str(number), "--json", "headRefOid"]), f"head of #{number}"
    )
    sha = str((head or {}).get("headRefOid") or "")
    if not sha:
        return []
    path = f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs?per_page={PAGE}"
    data = _json(run(["gh", "api", path]), f"check runs of #{number}")
    return [check_row(c) for c in (data or {}).get("check_runs") or [] if isinstance(c, dict)]


def check_log(run: Run, ref: str, max_chars: int) -> str:
    if not ref.startswith(CHECK_RUN) or not ref[len(CHECK_RUN) :].isdigit():
        raise ValueError(f"{ref!r} is not a GitHub check run ref ({CHECK_RUN}<id>)")
    ident = ref[len(CHECK_RUN) :]
    job = run(["gh", "api", f"repos/{{owner}}/{{repo}}/actions/jobs/{ident}/logs"])
    if job.returncode == 0 and (job.stdout or "").strip():
        return tail(job.stdout, max_chars)
    c = _json(
        run(["gh", "api", f"repos/{{owner}}/{{repo}}/check-runs/{ident}"]), f"check run {ident}"
    )
    return tail(_text((c or {}).get("output")), max_chars)


def reviews(run: Run, number: int) -> list[ReviewRow]:
    path = f"repos/{{owner}}/{{repo}}/pulls/{number}/reviews?per_page={PAGE}"
    rows = _json(run(["gh", "api", path]), f"reviews of #{number}")
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue  # a malformed row is skipped, as `checks` does
        user = r.get("user") or {}
        out.append(
            ReviewRow(
                login=str(user.get("login") or ""),
                kind="bot" if user.get("type") == "Bot" else "user",
                state=str(r.get("state") or "").lower(),
                commit=str(r.get("commit_id") or ""),
                body=str(r.get("body") or "").strip()[:THREAD_BODY_MAX],
            )
        )
    return out
