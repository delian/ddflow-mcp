"""`GitLab`, the forge adapter reached through ``glab`` — a second `Forge` adapter.

Kept in its own module so `ddflow.adapters.forge` stays under the 20 KB ceiling. The
port (`Forge`) and the registry (`FORGES`) live in `ddflow.adapters.forge`; this module
holds only `GitLab`, and importing it registers it under its `name` ("gitlab").
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .forge import (
    GITLAB,
    THREAD_BODY_MAX,
    Approval,
    CheckRow,
    ForgeError,
    ForgeUnavailable,
    PRInfo,
    ReviewRow,
    Thread,
    _check,
    _clip,
    _json,
    _run,
    tail,
)

#: The most approvers `view` looks up one by one (``GET /users/:id``) for their bot flag;
#: more than this and the approvers are "unknown" (nothing merges) rather than N calls.
APPROVERS_MAX = 20

#: Versions and notes are read newest first, `NOTES_PAGE` a page, at most `NOTES_PAGES`
#: pages. An approver whose "approved this merge request" note is not found by then stays
#: undated: never counted, named in the waiting row when nobody else counts -- never
#: guessed current. A bound, not a policy: it decides only how far ddflow looks.
NOTES_PAGE = 100
NOTES_PAGES = 5


#: A job's status -> (CheckRow.status, CheckRow.conclusion).
_GL_JOB = {
    "success": ("completed", "success"),
    "failed": ("completed", "failure"),
    "canceled": ("completed", "cancelled"),
    "skipped": ("completed", "skipped"),
    "running": ("in_progress", ""),
    "pending": ("queued", ""),
    "created": ("queued", ""),
    "waiting_for_resource": ("queued", ""),
    "preparing": ("queued", ""),
    "scheduled": ("queued", ""),
    # A manual job waits for a PERSON to start it, not for automation: said as GitHub says
    # a check needing action, so no consumer reads it as CI still progressing.
    "manual": ("completed", "action_required"),
}
_JOB = "job:"


def _gl_mergeable(status: str, has_conflicts: Any) -> str:
    if status in ("conflict", "need_rebase") or has_conflicts is True:
        return "conflicting"
    if status == "mergeable":
        return "mergeable"
    return "unknown" if status else ""


_GL_PIPELINE = {
    "success": "passing",
    "failed": "failing",
    "canceled": "failing",
    "running": "pending",
    "pending": "pending",
    "created": "pending",
    "waiting_for_resource": "pending",
    "preparing": "pending",
    "scheduled": "pending",
    "manual": "pending",
}


class GitLab:
    name = GITLAB

    def __init__(self, repo: Path):
        self.repo = repo

    def _api(self, *args: str, what: str) -> Any:
        return _json(_run(self.repo, ["glab", "api", *args]), what)

    def _raw(self, *args: str, what: str) -> str:
        """An API answer that is not JSON (a job trace)."""
        return _check(_run(self.repo, ["glab", "api", *args]), what)

    def base_queued(self, base: str) -> bool | None:
        """Whether the project merges through merge trains (a project setting, not per base).

        Merge-commit trains require merged-results pipelines (``merge_pipelines_enabled``).
        When that prerequisite is explicitly ``False`` and ``merge_method`` is not ``"ff"``
        (fast-forward merge trains), an immediate merge is still possible; when
        ``merge_pipelines_enabled`` is omitted or ``None``, keep the conservative ``True``
        if trains are on."""
        try:
            d = self._api("-X", "GET", "projects/:id", what="the project's merge settings")
        except (ForgeError, ForgeUnavailable):
            return None
        if not isinstance(d, dict):
            return None
        if not d.get("merge_trains_enabled"):
            return False
        if d.get("merge_pipelines_enabled") is False and d.get("merge_method") in (
            "merge",
            "rebase_merge",
        ):
            return False
        return True

    def checks(self, number: int) -> list[CheckRow]:
        """The jobs of the request's head pipeline, one `CheckRow` each (one page)."""
        d = self._api("-X", "GET", f"projects/:id/merge_requests/{number}", what=f"view !{number}")
        pipeline = (d or {}).get("head_pipeline") or {}
        if not pipeline.get("id"):
            return []
        jobs: list[Any] = []
        for page in range(1, NOTES_PAGES + 1):
            got = self._api(
                "-X",
                "GET",
                f"projects/:id/pipelines/{pipeline['id']}/jobs",
                "-f",
                f"per_page={NOTES_PAGE}",
                "-f",
                f"page={page}",
                what=f"jobs of pipeline {pipeline['id']} page {page}",
            )
            jobs += got or []
            if len(got or []) < NOTES_PAGE:
                break
        out = []
        for j in jobs or []:
            raw = str(j.get("status") or "")
            status, conclusion = _GL_JOB.get(raw, (raw or "unknown", ""))
            out.append(
                CheckRow(
                    name=str(j.get("name") or ""),
                    status=status,
                    conclusion=conclusion,
                    title=str(j.get("stage") or ""),
                    log_ref=f"{_JOB}{j.get('id')}",
                )
            )
        return out

    def check_log(self, ref: str, max_chars: int) -> str:
        if not ref.startswith(_JOB) or not ref[len(_JOB) :].isdigit():
            raise ValueError(f"{ref!r} is not a GitLab job ref ({_JOB}<id>)")
        trace = self._raw("-X", "GET", f"projects/:id/jobs/{ref[len(_JOB) :]}/trace", what=ref)
        return tail(trace, max_chars)

    def reviews(self, number: int) -> list[ReviewRow]:
        """GitLab's reviews are its approvals: every approver, state "approved". The
        approvals payload carries no bot flag, so each approver's kind is read as `view`
        reads it (``GET /users/:id``, at most `APPROVERS_MAX`); one that cannot be told is
        kind "unknown" -- never assumed a person."""
        ap = self._api(
            "-X",
            "GET",
            f"projects/:id/merge_requests/{number}/approvals",
            what=f"approvals !{number}",
        )
        rows = (ap or {}).get("approved_by") if isinstance(ap, dict) else None
        users = [
            r["user"] for r in rows or [] if isinstance(r, dict) and isinstance(r.get("user"), dict)
        ]
        out = []
        for i, user in enumerate(users):
            login = str(user.get("username") or "")
            kind = "unknown"
            if i < APPROVERS_MAX:
                try:
                    kind = self._approver(user, "").kind
                except (ForgeUnavailable, ForgeError):
                    kind = "unknown"
            out.append(ReviewRow(login, kind, "approved"))
        return out

    def _info(self, d: dict[str, Any], approved: bool) -> PRInfo:
        state = {"opened": "open", "locked": "open"}.get(d.get("state", ""), d.get("state", ""))
        status = d.get("detailed_merge_status") or ""
        if status == "requested_changes":
            review = "changes_requested"
        elif approved:
            review = "approved"
        else:
            review = "pending"
        pipeline = (d.get("head_pipeline") or {}).get("status") or ""
        return PRInfo(
            number=int(d.get("iid") or 0),
            url=d.get("web_url", ""),
            state=state or "open",
            review=review,
            checks=_GL_PIPELINE.get(pipeline, ""),
            base=d.get("target_branch", ""),
            head=d.get("source_branch", ""),
            head_sha=d.get("sha") or "",
            merge_sha=d.get("merge_commit_sha") or d.get("squash_commit_sha") or "",
            draft=bool(d.get("draft")),
            mergeable=_gl_mergeable(status, d.get("has_conflicts")),
        )

    def find(self, head: str) -> PRInfo | None:
        rows = self._api(
            "-X",
            "GET",
            "projects/:id/merge_requests",
            "-f",
            f"source_branch={head}",
            "-f",
            "state=all",
            what=f"list merge requests for {head}",
        )
        if not rows:
            return None
        rows.sort(key=lambda r: (r.get("state") != "opened", -int(r["iid"])))
        return self.view(int(rows[0]["iid"]))

    def view(self, number: int) -> PRInfo:
        d = self._api("-X", "GET", f"projects/:id/merge_requests/{number}", what=f"view !{number}")
        ap = self._api(
            "-X",
            "GET",
            f"projects/:id/merge_requests/{number}/approvals",
            what=f"approvals !{number}",
        )
        # `approved` alone is true on a project with no approval rules at all -- "nobody
        # needed to approve" is not "somebody approved". A named approver is required.
        approved = bool(ap and ap.get("approved") and ap.get("approved_by"))
        info = self._info(d, approved)
        if info.review == "approved" and info.state == "open":
            self._approvers(info, d, ap)
        if info.review == "changes_requested":
            notes = self._api(
                "-X",
                "GET",
                f"projects/:id/merge_requests/{number}/notes",
                "-f",
                "sort=asc",
                what=f"notes !{number}",
            )
            info.feedback = _clip(
                [
                    f"{(n.get('position') or {}).get('new_path', '')}"
                    f"{':' + str((n.get('position') or {}).get('new_line')) if (n.get('position') or {}).get('new_line') else ''} "
                    f"{(n.get('author') or {}).get('username', '?')}: {n.get('body', '')}"
                    for n in notes or []
                    if not n.get("system")
                ]
            )
        return info

    def _approvers(self, info: PRInfo, d: dict[str, Any], ap: dict[str, Any]) -> None:
        """Who approved (the approvals API's ``approved_by``), the author, and the login
        glab acts as (``GET /user``). The approvals payload's users carry no ``bot`` flag,
        so each approver is looked up (``GET /users/:id``, which does), at most
        `APPROVERS_MAX` of them. Any lookup that fails, or more approvers than that, leaves
        the approvers unknown -- which merges nothing."""
        rows = [(r or {}).get("user") or {} for r in ap.get("approved_by") or []]
        if len(rows) > APPROVERS_MAX:
            info.approvals_note = f"more than {APPROVERS_MAX} approvers; not looked up one by one"
            return
        names = [str(u.get("username") or "") for u in rows]
        try:
            me = self._api("-X", "GET", "user", what="the login glab acts as")
            info.head_at = self._pushed_at(info.number, info.head_sha)
            if not info.head_at:
                raise ForgeUnavailable(
                    f"!{info.number}: the current head is not among its versions"
                )
            times = self._approval_times(info.number, set(names))
            out = [self._approver(u, times.get(n, "")) for u, n in zip(rows, names, strict=True)]
        except (ForgeUnavailable, ForgeError) as exc:
            info.approvals_note = f"the approvers could not be read: {exc}"[:300]
            return
        info.approvals = out
        info.author = str((d.get("author") or {}).get("username") or "")
        info.viewer = str((me or {}).get("username") or "") if isinstance(me, dict) else ""
        info.approvals_known = True

    def _pushed_at(self, number: int, head_sha: str) -> str:
        """When the version whose head is `head_sha` was created (the forge's text; "" when
        not found). The MR's versions are paged (`NOTES_PAGE` a page, at most `NOTES_PAGES`
        pages) until it is found. GitLab names no commit per approval and keeps approvals
        across a push unless the project resets them: this is what an approval is dated
        against (`ddflow.core.pr_approvers`)."""
        for page in range(1, NOTES_PAGES + 1):
            versions = self._api(
                "-X",
                "GET",
                f"projects/:id/merge_requests/{number}/versions",
                "-f",
                f"per_page={NOTES_PAGE}",
                "-f",
                f"page={page}",
                what=f"versions !{number} page {page}",
            )
            for v in versions or []:
                if isinstance(v, dict) and v.get("head_commit_sha") == head_sha:
                    return str(v.get("created_at") or "")
            if len(versions or []) < NOTES_PAGE:
                break
        return ""

    def _approval_times(self, number: int, wanted: set[str]) -> dict[str, str]:
        """Each wanted user's LATEST "approved this merge request" system note time (the
        forge's text), from the notes newest first, stopping once all are found or the
        pages run out. An approver not found stays undated (never counted)."""
        latest: dict[str, str] = {}
        for page in range(1, NOTES_PAGES + 1):
            notes = self._api(
                "-X",
                "GET",
                f"projects/:id/merge_requests/{number}/notes",
                "-f",
                "sort=desc",
                "-f",
                "order_by=created_at",
                "-f",
                f"per_page={NOTES_PAGE}",
                "-f",
                f"page={page}",
                what=f"approval notes !{number} page {page}",
            )
            for n in notes or []:
                body = str((n or {}).get("body") or "").strip().lower()
                who = str((n.get("author") or {}).get("username") or "")
                if n.get("system") and body.startswith("approved this merge request"):
                    if who in wanted and who not in latest:
                        latest[who] = str(n.get("created_at") or "")
            if wanted <= set(latest) or len(notes or []) < NOTES_PAGE:
                break
        return latest

    def _approver(self, user: dict[str, Any], at: str) -> Approval:
        """One approver, its bot flag read from ``GET /users/:id``. A flag that is not a
        plain true/false (no id, an empty body, an older entity without ``bot``) is NOT
        "user": it raises, and the caller leaves every approver unknown."""
        login = str(user.get("username") or "")
        bot = user.get("bot")
        if not isinstance(bot, bool) and user.get("id") is not None:
            full = self._api("-X", "GET", f"users/{user['id']}", what=f"user {login}")
            bot = full.get("bot") if isinstance(full, dict) else None
        if not isinstance(bot, bool):
            raise ForgeUnavailable(f"GitLab did not say whether approver {login!r} is a bot")
        return Approval(login, "bot" if bot else "user", at)

    def create(self, *, head, base, title, body, draft, labels, reviewers) -> PRInfo:
        argv = ["glab", "mr", "create", "--source-branch", head, "--target-branch", base]
        argv += ["--title", title, "--description", body, "--yes"]
        if draft:
            argv.append("--draft")
        if labels:
            argv += ["--label", ",".join(labels)]
        if reviewers:
            argv += ["--reviewer", ",".join(reviewers)]
        _check(_run(self.repo, argv), f"glab mr create --source-branch {head}")
        found = self.find(head)
        if found is None:
            raise ForgeUnavailable(
                f"glab mr create reported success but no request exists for {head}"
            )
        return found

    def merge(self, number: int, *, strategy: str, head_sha: str, auto: bool) -> str:
        args = ["-X", "PUT", f"projects/:id/merge_requests/{number}/merge"]
        args += ["-f", f"squash={'true' if strategy == 'squash' else 'false'}"]
        if head_sha:
            args += ["-f", f"sha={head_sha}"]
        if auto:
            # `auto_merge` is the current name; `merge_when_pipeline_succeeds` the one
            # older instances know. GitLab ignores a parameter it does not recognise.
            args += ["-f", "auto_merge=true", "-f", "merge_when_pipeline_succeeds=true"]
        d = self._api(*args, what=f"merge !{number}")
        return (d or {}).get("web_url", "") if isinstance(d, dict) else ""

    def threads(self, number: int) -> list[Thread]:
        rows = self._api(
            "-X",
            "GET",
            f"projects/:id/merge_requests/{number}/discussions",
            "-f",
            "per_page=100",
            what=f"discussions of !{number}",
        )
        out = []
        for d in rows or []:
            notes = [n for n in d.get("notes") or [] if not n.get("system")]
            if not notes or not any(n.get("resolvable") for n in notes):
                continue  # a plain comment is not a thread that can be resolved
            first = notes[0]
            pos = first.get("position") or {}
            resolvable = [n for n in notes if n.get("resolvable")]
            out.append(
                Thread(
                    id=str(d.get("id", "")),
                    path=pos.get("new_path") or pos.get("old_path") or "",
                    line=int(pos.get("new_line") or pos.get("old_line") or 0),
                    resolved=all(n.get("resolved") for n in resolvable),
                    author=(first.get("author") or {}).get("username", ""),
                    body=(first.get("body") or "").strip()[:THREAD_BODY_MAX],
                    replies=len(notes) - 1,
                )
            )
        return out

    def reply(self, number: int, thread_id: str, body: str) -> None:
        self._api(
            "-X",
            "POST",
            f"projects/:id/merge_requests/{number}/discussions/{thread_id}/notes",
            "-f",
            f"body={body}",
            what=f"reply on discussion {thread_id} of !{number}",
        )

    def resolve(self, number: int, thread_id: str) -> None:
        self._api(
            "-X",
            "PUT",
            f"projects/:id/merge_requests/{number}/discussions/{thread_id}",
            "-f",
            "resolved=true",
            what=f"resolve discussion {thread_id} of !{number}",
        )

    def set_base(self, number: int, base: str) -> None:
        self._api(
            "-X",
            "PUT",
            f"projects/:id/merge_requests/{number}",
            "-f",
            f"target_branch={base}",
            what=f"retarget !{number}",
        )
