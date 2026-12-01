"""A stand-in for the `gh` CLI, backed by a REAL bare git remote.

Real where it matters: pushes land in an actual bare repository, a merge is an actual
`git merge` pushed to it, and head/merge shas are read from it -- so a test that checks
"the merge commit is on main" is checking git, not this file. What is faked is only the
forge's bookkeeping (numbers, reviews, checks), kept in one JSON file the test can edit
to play the reviewer.

Installed by `install(tmp_path, remote)`, which writes an executable `gh` onto a bin dir
the test prepends to PATH. Every invocation is appended to `calls` in the state, so a
test can assert what was (and was NOT) asked of the forge.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

STATE_ENV = "FAKEFORGE_STATE"


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def _save(path: Path, st: dict) -> None:
    path.write_text(json.dumps(st, indent=2))


def _git(*args: str, cwd: str | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _sha(remote: str, branch: str) -> str:
    try:
        return _git("--git-dir", remote, "rev-parse", f"refs/heads/{branch}")
    except subprocess.CalledProcessError:
        return ""


def _commits(st: dict, pr: dict) -> list[dict]:
    """The PR's own commits (`gh pr view --json commits`): the head's, not on the base."""
    if "commit_count" in pr:
        return [{"oid": f"{i:040x}"} for i in range(pr["commit_count"])]
    head = pr.get("merged_head") or _sha(st["remote"], pr["head"])
    try:
        base = pr.get("base_at_open") or _git(
            "--git-dir", st["remote"], "merge-base", head, f"refs/heads/{pr['base']}"
        )
        out = _git("--git-dir", st["remote"], "rev-list", f"{base}..{head}")
    except subprocess.CalledProcessError:
        return []
    return [{"oid": o} for o in out.split()]


def _view(st: dict, pr: dict) -> dict:
    head_sha = pr.get("merged_head") or _sha(st["remote"], pr["head"])
    return {
        "number": pr["number"],
        "url": pr["url"],
        "state": pr["state"],
        "isDraft": pr.get("draft", False),
        "reviewDecision": pr.get("review", "REVIEW_REQUIRED"),
        "statusCheckRollup": pr.get("checks", []),
        "baseRefName": pr["base"],
        "headRefName": pr["head"],
        "headRefOid": head_sha,
        "mergeCommit": {"oid": pr["merge_sha"]} if pr.get("merge_sha") else None,
        "latestReviews": pr.get("reviews", []),
        "commits": _commits(st, pr),
    }


def _arg(argv: list[str], flag: str, default: str = "") -> str:
    return argv[argv.index(flag) + 1] if flag in argv else default


def merge_on_remote(st: dict, pr: dict, how: str = "--merge") -> str:
    """Perform the merge for real, in a scratch clone, and push it to the remote."""
    remote = st["remote"]
    pr["commit_count"] = len(_commits(st, {k: v for k, v in pr.items() if k != "commit_count"}))
    with tempfile.TemporaryDirectory() as tmp:
        _git("clone", "-q", remote, tmp)
        for k, v in (("user.email", "forge@example.com"), ("user.name", "Forge")):
            _git("config", k, v, cwd=tmp)
        _git("checkout", "-q", pr["base"], cwd=tmp)
        if st.get("foreign_on_merge"):
            # Someone else lands on the base between ddflow's look and the merge.
            (Path(tmp) / "foreign.txt").write_text("foreign\n")
            _git("add", "foreign.txt", cwd=tmp)
            _git("commit", "-qm", "foreign commit", cwd=tmp)
            _git("push", "-q", "origin", pr["base"], cwd=tmp)
        if how == "--rebase":
            # GitHub's "rebase and merge": the PR's commits replayed one by one on top of
            # the base -- N new commits, no merge commit, a fast-forward.
            _git("checkout", "-q", "-b", "_rebased", f"origin/{pr['head']}", cwd=tmp)
            # Always new commits, even when the base has not moved (a different committer),
            # as GitHub's rebase-merge makes -- never a fast-forward onto the same shas.
            env = {"GIT_COMMITTER_NAME": "GitHub", "GIT_COMMITTER_EMAIL": "noreply@github.com"}
            subprocess.run(
                ["git", "rebase", "-q", "--force-rebase", f"origin/{pr['base']}"],
                cwd=tmp,
                check=True,
                capture_output=True,
                env={**os.environ, **env},
            )
            _git("push", "-q", "origin", f"_rebased:{pr['base']}", cwd=tmp)
            sha = _git("rev-parse", "HEAD", cwd=tmp)
            pr["merged_head"] = _sha(remote, pr["head"])
            pr["state"] = "MERGED"
            pr["merge_sha"] = sha
            return sha
        if how == "--squash":
            _git("merge", "--squash", f"origin/{pr['head']}", cwd=tmp)
            _git("commit", "-qm", f"{pr['title']} (#{pr['number']})", cwd=tmp)
        else:
            _git(
                "merge", "--no-ff", "-m", f"Merge #{pr['number']}", f"origin/{pr['head']}", cwd=tmp
            )
        _git("push", "-q", "origin", pr["base"], cwd=tmp)
        sha = _git("rev-parse", "HEAD", cwd=tmp)
    pr["merged_head"] = _sha(remote, pr["head"])
    pr["state"] = "MERGED"
    pr["merge_sha"] = sha
    return sha


def _approvers(st: dict, prs: list[dict], argv: list[str]) -> dict | None:
    """Who approved, with each actor's GraphQL type, and who ddflow's gh acts as; None
    plays a failed call (``approvers_down``)."""
    if st.get("approvers_down"):
        return None
    number = int(next(a for a in argv if a.startswith("number=")).split("=", 1)[1])
    pr = next(p for p in prs if p["number"] == number)
    nodes = [
        {
            "state": r.get("state"),
            "commit": r.get("commit"),
            "author": {
                "__typename": r.get("author", {}).get("__typename", "User"),
                "login": r.get("author", {}).get("login", ""),
            },
        }
        for r in pr.get("reviews", [])
    ]
    viewer = st.get("viewer", "operator")
    author = {"__typename": "User", "login": pr.get("author", viewer)}
    return {
        "data": {
            "viewer": {"login": viewer},
            "repository": {
                "pullRequest": {"author": author, "latestOpinionatedReviews": {"nodes": nodes}}
            },
        }
    }


def main(argv: list[str]) -> int:  # noqa: C901, PLR0911 -- one branch per faked verb
    path = Path(os.environ[STATE_ENV])
    st = _load(path)
    st.setdefault("calls", []).append(argv)
    prs = st.setdefault("prs", [])

    def done(code: int = 0, out: str = "", err: str = "") -> int:
        _save(path, st)
        if out:
            print(out)
        if err:
            print(err, file=sys.stderr)
        return code

    if st.get("offline"):
        return done(1, err="error connecting to api.github.com: could not resolve host")
    if argv[:2] == ["pr", "list"]:
        head = _arg(argv, "--head")
        rows = [{"number": p["number"], "state": p["state"]} for p in prs if p["head"] == head]
        return done(out=json.dumps(rows))
    if argv[:2] == ["pr", "view"]:
        pr = next((p for p in prs if p["number"] == int(argv[2])), None)
        if pr is None:
            return done(1, err=f"no pull requests found for {argv[2]}")
        return done(out=json.dumps(_view(st, pr)))
    if argv[:2] == ["pr", "create"]:
        head, base = _arg(argv, "--head"), _arg(argv, "--base")
        if not _sha(st["remote"], head):
            return done(1, err=f"head branch {head} does not exist on the remote")
        number = len(prs) + 1
        pr = {
            "number": number,
            "url": f"https://github.com/o/r/pull/{number}",
            "state": "OPEN",
            "head": head,
            "base": base,
            "title": _arg(argv, "--title"),
            "body": Path(_arg(argv, "--body-file")).read_text(),
            "draft": "--draft" in argv,
            "review": "REVIEW_REQUIRED",
        }
        prs.append(pr)
        return done(out=pr["url"])
    if argv[:2] == ["pr", "merge"]:
        pr = next(p for p in prs if p["number"] == int(argv[2]))
        if "--auto" in argv:
            pr["auto"] = True
            return done()
        if st.get("protected") and pr.get("review") != "APPROVED":
            return done(1, err="the base branch policy prohibits the merge")
        want = _arg(argv, "--match-head-commit")
        if want and want != _sha(st["remote"], pr["head"]):
            return done(1, err="head branch was modified")
        if st.get("merge_queue"):
            # A queue-protected branch: the merge ENQUEUES, and the request stays open.
            st["queue_seq"] = st.get("queue_seq", 0) + 1
            pr["queue"] = {"seq": st["queue_seq"], "state": "QUEUED"}
            return done(out=f"Pull request #{pr['number']} will be added to the merge queue")
        how = next((f for f in ("--merge", "--squash", "--rebase") if f in argv), "--merge")
        merge_on_remote(st, pr, how)
        return done()
    if argv[:2] == ["pr", "edit"]:
        pr = next(p for p in prs if p["number"] == int(argv[2]))
        pr["base"] = _arg(argv, "--base", pr["base"])
        return done()
    if argv[:2] == ["api", "graphql"]:
        query = next(a for a in argv if a.startswith("query=")).split("=", 1)[1]
        if st.get("graphql_down"):
            return done(1, err="API rate limit exceeded")
        if "reviewThreads" in query:
            number = int(next(a for a in argv if a.startswith("number=")).split("=", 1)[1])
            pr = next(p for p in prs if p["number"] == number)
            nodes = [
                {
                    "id": t["id"],
                    "isResolved": t.get("resolved", False),
                    "isOutdated": t.get("outdated", False),
                    "path": t.get("path"),
                    "line": t.get("line"),
                    "comments": {
                        "totalCount": len(t["comments"]),
                        "nodes": t["comments"],
                    },
                }
                for t in pr.get("threads", [])
            ]
            body = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": nodes}}}}}
            return done(out=json.dumps(body))
        if "latestOpinionatedReviews" in query:
            answer = _approvers(st, prs, argv)
            if answer is None:
                return done(1, err="API rate limit exceeded")
            return done(out=json.dumps(answer))
        if "resolveReviewThread" in query or "addPullRequestReviewThreadReply" in query:
            tid = next(a for a in argv if a.startswith("thread=")).split("=", 1)[1]
            thread = next((t for p in prs for t in p.get("threads", []) if t["id"] == tid), None)
            if thread is None:
                err = json.dumps({"errors": [{"message": f"Could not resolve to a node {tid}"}]})
                return done(out=err)
            if "resolveReviewThread" in query:
                thread["resolved"] = True
            else:
                text = next(a for a in argv if a.startswith("body=")).split("=", 1)[1]
                thread["comments"].append({"author": {"login": "ddflow-agent"}, "body": text})
            return done(out=json.dumps({"data": {"ok": True}}))
        if "mergeQueue(branch" in query:  # does the base have a merge queue at all
            queue = {"id": "MQ_1"} if st.get("merge_queue") else None
            return done(out=json.dumps({"data": {"repository": {"mergeQueue": queue}}}))
        number = int(next(a for a in argv if a.startswith("number=")).split("=", 1)[1])
        pr = next(p for p in prs if p["number"] == number)
        entry = pr.get("queue")
        if entry:
            # Position is the entry's rank among those still queued, so it moves up as
            # entries land or are ejected -- like the real queue's.
            ahead = [p for p in prs if p.get("queue") and p["queue"]["seq"] < entry["seq"]]
            entry = {"position": len(ahead) + 1, "state": entry["state"]}
        return done(
            out=json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {"isInMergeQueue": bool(entry), "mergeQueueEntry": entry}
                        }
                    }
                }
            )
        )
    if argv[0] == "api" and argv[1].endswith("/comments"):
        number = int(argv[1].split("/")[-2])
        pr = next(p for p in prs if p["number"] == number)
        return done(out=json.dumps(pr.get("comments", [])))
    return done(2, err=f"fake gh: unsupported {argv}")


def install(tmp: Path, remote: Path) -> tuple[Path, Path]:
    """Write the fake `gh` and its state file. Returns (bin_dir, state_file)."""
    bindir = tmp / "fakebin"
    bindir.mkdir(exist_ok=True)
    state = tmp / "forge.json"
    _save(state, {"remote": str(remote), "prs": [], "calls": []})
    exe = bindir / "gh"
    exe.write_text(
        f"#!{sys.executable}\n"
        f"import sys; sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
        "import fakeforge; sys.exit(fakeforge.main(sys.argv[1:]))\n"
    )
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return bindir, state


class Forge:
    """The test's handle on the fake: read it, and play the reviewer."""

    def __init__(self, state: Path):
        self.path = state

    @property
    def st(self) -> dict:
        return _load(self.path)

    def pr(self, number: int) -> dict:
        return next(p for p in self.st["prs"] if p["number"] == number)

    def edit(self, number: int, **fields) -> None:
        st = self.st
        pr = next(p for p in st["prs"] if p["number"] == number)
        pr.update(fields)
        _save(self.path, st)

    def set(self, **fields) -> None:
        st = self.st
        st.update(fields)
        _save(self.path, st)

    def _head(self, number: int) -> str:
        return _sha(self.st["remote"], self.pr(number)["head"])

    def approve(
        self,
        number: int,
        *,
        decision: bool = True,
        login: str = "alice",
        typename: str = "User",
        keep: bool = False,
    ) -> None:
        """Approve the CURRENT head as ``login`` (a GraphQL ``typename`` of "Bot" plays an
        app such as Claude Approvals). ``decision=False`` plays a repo with no required-
        review rule, where GitHub reports `reviewDecision` as null. ``keep`` adds this
        review to the ones already there (latestReviews holds one per reviewer)."""
        review = {
            "author": {"login": login, "__typename": typename},
            "state": "APPROVED",
            "body": "",
            "commit": {"oid": self._head(number)},
        }
        before = [r for r in self.pr(number).get("reviews", []) if keep]
        before = [r for r in before if r["author"]["login"] != login]
        self.edit(number, review="APPROVED" if decision else None, reviews=[*before, review])

    def request_changes(
        self, number: int, body: str, comments: list[dict] | None = None, *, decision: bool = True
    ) -> None:
        self.edit(
            number,
            review="CHANGES_REQUESTED" if decision else None,
            reviews=[
                {
                    "author": {"login": "alice"},
                    "state": "CHANGES_REQUESTED",
                    "body": body,
                    "commit": {"oid": self._head(number)},
                }
            ],
            comments=comments or [],
        )

    def merge_as_human(self, number: int, how: str = "--merge") -> str:
        st = self.st
        pr = next(p for p in st["prs"] if p["number"] == number)
        sha = merge_on_remote(st, pr, how)
        _save(self.path, st)
        return sha

    def add_thread(
        self,
        number: int,
        tid: str,
        body: str,
        *,
        path: str = "a.py",
        line: int = 3,
        resolved: bool = False,
        outdated: bool = False,
    ) -> None:
        """A reviewer opens a line thread."""
        st = self.st
        pr = next(p for p in st["prs"] if p["number"] == number)
        pr.setdefault("threads", []).append(
            {
                "id": tid,
                "path": path,
                "line": line,
                "resolved": resolved,
                "outdated": outdated,
                "comments": [{"author": {"login": "alice"}, "body": body}],
            }
        )
        _save(self.path, st)

    def thread(self, number: int, tid: str) -> dict:
        return next(t for t in self.pr(number)["threads"] if t["id"] == tid)

    def queue_land(self, number: int) -> str:
        """The queue got to it: the merge happens now, and the entry goes away."""
        st = self.st
        pr = next(p for p in st["prs"] if p["number"] == number)
        sha = merge_on_remote(st, pr, "--merge")
        pr.pop("queue", None)
        _save(self.path, st)
        return sha

    def queue_eject(self, number: int) -> None:
        """The queue's own build failed: the entry is dropped, the request stays open."""
        st = self.st
        pr = next(p for p in st["prs"] if p["number"] == number)
        pr.pop("queue", None)
        pr["checks"] = [{"conclusion": "FAILURE", "status": "COMPLETED"}]
        _save(self.path, st)

    def calls(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.st["calls"] if c[: len(prefix)] == list(prefix)]
