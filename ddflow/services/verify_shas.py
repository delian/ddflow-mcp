"""`ddflow verify shas`: is each completed task's recorded sha real, on main, or rewritten?

A completion records the commit it landed as. Three things go wrong with that record:
it is empty ("completed as -") for a task that did merge, it names a commit that a history
rewrite orphaned, or it names a commit that is gone. For the last two the work usually
still sits on main under another hash, so this module finds that equivalent -- by patch-id
first (the same diff), then by the paths the completion recorded as landed -- and reports
``rewritten, equivalent <sha>`` rather than an accusation. Only when nothing matches is the
sha ``missing``.

Pure over a ledger (`services/ledger.build`) and git; no events are written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..infra.worktree import default_branch, git

OK = "ok"
REWRITTEN = "rewritten"
MISSING = "missing"
NONE = "none"  # nothing was merged for it: a doc-only or abandoned completion, not an error


@dataclass
class ShaRow:
    item: str
    status: str
    sha: str = ""
    equivalent: str = ""
    how: str = ""

    def line(self) -> str:
        if self.status == OK:
            return f"{self.item}: ok {self.sha[:10]}"
        if self.status == REWRITTEN:
            return (
                f"{self.item}: rewritten, equivalent {self.equivalent[:10]} "
                f"(recorded {self.sha[:10]}, matched by {self.how})"
            )
        if self.status == NONE:
            return f"{self.item}: no sha, none expected (nothing was merged for it)"
        return f"{self.item}: missing -- {self.how or 'no commit on main matches the recorded one'}"

    def as_data(self) -> dict[str, Any]:
        return {
            "item": self.item,
            "status": self.status,
            "sha": self.sha,
            "equivalent": self.equivalent,
            "how": self.how,
        }


def _patch_id(repo: Path, sha: str) -> str:
    shown = git(repo, "show", "--first-parent", "-m", "--format=", sha, timeout=60)
    if not shown.ok or not shown.out.strip():
        return ""
    got = git(repo, "patch-id", "--stable", input=shown.out + "\n", timeout=60)
    return got.out.split()[0] if got.ok and got.out.split() else ""


def _commit_exists(repo: Path, sha: str) -> bool:
    return git(repo, "cat-file", "-e", f"{sha}^{{commit}}", timeout=60).ok


def _is_ancestor(repo: Path, sha: str, branch: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", sha, branch, timeout=60).ok


def _candidates(repo: Path, branch: str, paths: list[str], depth: int = 400) -> list[str]:
    """The newest `depth` commits on `branch` (touching `paths`): how far back an
    equivalent is looked for."""
    args = ["log", "--format=%H", f"-n{depth}", branch]
    if paths:
        args += ["--", *paths[:20]]
    r = git(repo, *args, timeout=60)
    return r.out.split() if r.ok else []


def _paths_of(repo: Path, sha: str) -> list[str]:
    r = git(repo, "show", "--first-parent", "-m", "--name-only", "--format=", sha, timeout=60)
    return [p for p in r.out.splitlines() if p.strip()] if r.ok else []


def _mentions(repo: Path, commit: str, item: str) -> bool:
    msg = git(repo, "log", "-1", "--format=%B", commit, timeout=60)
    return (
        bool(item)
        and msg.ok
        and re.search(rf"(?<![\w-]){re.escape(item)}(?![\w-])", msg.out) is not None
    )


def _mentions_landing(repo: Path, commit: str, item: str) -> bool:
    """The commit names the item and is not a revert (a "revert" word anywhere in the
    subject, or git's own "This reverts commit" line in the body)."""
    msg = git(repo, "log", "-1", "--format=%B", commit, timeout=60)
    subject = msg.out.splitlines()[0].lower() if msg.out else ""
    undone = (
        re.search(r"\brevert(s|ed|ing)?\b", subject) is not None
        or "this reverts commit" in msg.out.lower()
    )
    return not undone and _mentions(repo, commit, item)


def _equivalent(
    repo: Path, branch: str, sha: str, landed: list[str], item: str = ""
) -> tuple[str, str]:
    """``(commit, how)`` of a commit on `branch` equal to `sha`, or ``("", "")``.

    The patch-id is the identity. The landed-paths fallback (the recorded commit is gone)
    is weaker, so it takes a commit touching EXACTLY the recorded paths whose message names
    the item: a later commit that merely touches the same file is not the landing."""
    paths = landed or (_paths_of(repo, sha) if _commit_exists(repo, sha) else [])
    cands = _candidates(repo, branch, paths)
    if _commit_exists(repo, sha):
        # The recorded commit can be diffed, so only an equal patch-id is its twin: a
        # different diff on the same paths is other work.
        want = _patch_id(repo, sha)
        for c in cands if want else ():
            if c != sha and _patch_id(repo, c) == want:
                return c, "patch-id"
        return "", ""
    if landed:
        need = set(landed)
        # Only an UNAMBIGUOUS match is a twin: when several commits touch exactly these
        # paths and name the item (a WIP, the landing, a follow-up), which one landed is
        # not knowable from paths, so none is claimed.
        hits = [
            c for c in cands if need == set(_paths_of(repo, c)) and _mentions_landing(repo, c, item)
        ]
        if len(hits) == 1:
            return hits[0], "landed paths"
    return "", ""


def check_item(
    repo: Path, led: dict[str, Any] | None, *, item: str, merged_sha: str = ""
) -> ShaRow:
    """One completed item's sha verdict. `led` is its ledger (None: never completed)."""
    sha = (led or {}).get("sha", "") or ""
    if not sha:
        if merged_sha:
            return ShaRow(
                item,
                MISSING,
                "",
                how=f"completed with no sha although it merged as {merged_sha[:10]}",
            )
        return ShaRow(item, NONE)
    branch = default_branch(repo)
    if _commit_exists(repo, sha) and _is_ancestor(repo, sha, branch):
        return ShaRow(item, OK, sha)
    landed = list(((led or {}).get("done") or {}).get("files") or [])
    twin, how = _equivalent(repo, branch, sha, landed, item)
    if twin:
        return ShaRow(item, REWRITTEN, sha, twin, how)
    why = "not an ancestor of" if _commit_exists(repo, sha) else "not in this repository, and"
    return ShaRow(
        item, MISSING, sha, how=f"{sha[:10]} is {why} {branch} with no equivalent commit found"
    )


def equivalence_note(repo: Path, sha: str) -> str:
    """For `complete --sha`: "" when `sha` is on the default branch, else what to know."""
    if not sha:
        return ""
    branch = default_branch(repo)
    if _commit_exists(repo, sha) and _is_ancestor(repo, sha, branch):
        return ""
    twin, how = _equivalent(repo, branch, sha, [])
    if twin:
        return (
            f"sha {sha[:10]} is not an ancestor of {branch}; an equivalent commit is "
            f"{twin[:10]} (matched by {how}). Prefer --sha {twin[:10]}."
        )
    return f"sha {sha[:10]} is not an ancestor of {branch} and no equivalent commit was found."
