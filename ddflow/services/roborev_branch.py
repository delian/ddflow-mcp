"""The standards gate's roborev run on the item's COMBINED branch diff (B37468487fb).

`roborev review --branch --wait --local` gave no result in 200 s on a loaded shared host:
it reviewed commit by commit and blocked with no bound. This enqueues ONE range job over
the whole branch (`roborev review --since <merge-base>`), waits for it a configurable
`[gates].standards_wait_s`, and says WHY when it gives nothing: a timeout names the job
(left running; `roborev wait --job <id>` later) and the host, so the gate is recorded
`unavailable` with a reason rather than silently. Exit 0 reviewed clean, 1 findings,
2 could not run / no result in time (never a pass).

    python -m ddflow.services.roborev_branch [--base main] [--wait-s N] [--job N]

The wait is queue-aware (DX-roborev-speed): a timeout reports the job's place in
roborev's queue ("position 3 of 6 queued, 1 running, ETA ~12 min"), and the result is
`unavailable` with a PENDING-RERUN marker naming the job. A sha that already has a
queued/running/done job is never enqueued again (its job is reused), so the re-run path
for a standards gate left `unavailable` is simply to run this again once the queue has
drained -- it collects the same job -- or `--job N` to collect that job by id.

The author's own model never reviews (D-reviewer-independence-soft). Where it is the only model roborev
is configured with, nothing is enqueued; a job it ran all the same is `unavailable`, with the review
shown and no line to record it (B-roborev-reviews-with-author-model).
"""

from __future__ import annotations

import argparse
import contextlib
import re
import shlex
import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from ..adapters.env import DEFAULT as ENV
from ..config import Config
from ..config_sections.agent import family_for, family_name_of
from ..core import clock
from ..core.digest import content_digest
from ..core.model import State, fold
from ..infra import fsio, proc
from ..infra import worktree as W
from ..infra.log import EventLog
from . import leases as L
from . import roborev as RR
from . import roborev_routes as ROUTES
from .gates.reviewers import family_of_name_or_value as _family
from .gates.reviewers import is_author_model


@dataclass
class Result:
    outcome: str  #: "clean" | "findings" | "unavailable"
    reason: str = ""
    job: int | None = None
    sha: str = ""
    text: str = ""
    pending_rerun: bool = False  #: the job may still finish: collect it with --job N
    reviewer: str = ""  #: what the job's own record says ran it (its model, else its agent)
    model_said: bool = False  #: that record names the model, not the agent alone

    @property
    def exit(self) -> int:
        return {"clean": 0, "findings": 1}.get(self.outcome, 2)


def _git(where: Path, *argv: str) -> str:
    r = W.git(where, *argv)
    return r.out.strip() if r.code == 0 else ""


def _pluck_job_id(enqueue_out: str) -> int | None:
    """The id the enqueue's own WORDS printed (`Enqueued job N ...`), None when they named no
    job (the only case a list read may decide it)."""
    m = re.search(r"\bjob\s*[#:=]?\s*(\d+)\b", enqueue_out, re.IGNORECASE)
    return int(m.group(1)) if m else None


def _find_job(jobs: list, where: Path, sha: str, enqueue_out: str) -> int | None:
    """The enqueued job's id: the enqueue's own words first, else the newest list record
    covering ``sha`` among ``jobs``. The newest covering record wins: a re-enqueue after a
    failed record gets a NEW id and a POST-enqueue list contains it, so a stale failed
    record cannot beat it."""
    if (m := _pluck_job_id(enqueue_out)) is not None:
        return m
    ids = [
        int(j["id"]) for j in jobs
        if RR._covers(str(j.get("git_ref") or ""), sha) and "id" in j
    ]  # fmt: skip
    return max(ids) if ids else None


_LIVE = ("queued", "running")


def _list(exe: str, where: Path) -> tuple[list[dict], str]:
    """(the jobs, the read's failure note): ONE reader for the whole wait surface
    (`roborev._read_list`), so an ask that failed or printed no usable JSON comes back as a
    NOTE here too -- it never collapses to `[]`, which says "no jobs in this repository"."""
    return RR._read_list(exe, where)


def _reusable_job(jobs: list[dict], sha: str, mb: str) -> int | None:
    """The newest queued/running/done review job of exactly this work (the range from
    ``mb`` to it; a single-commit job is not the branch review), so one sha is never enqueued twice."""
    ids = []
    for j in jobs:
        ref = str(j.get("git_ref") or "")
        if j.get("job_type", "review") not in RR._REVIEW_JOBS or j.get("status") not in (
            *_LIVE,
            "done",
        ):
            continue
        if not RR._covers(ref, sha) or RR._job_id(j) is None:
            continue
        start = ref.rsplit("..", 1)[0].strip().rstrip(".").lower() if ".." in ref else ""
        if not (len(start) >= RR._MIN_ABBREV and mb.startswith(start)):
            continue  # a single commit, or a range from elsewhere, is not the branch review
        ids.append(RR._job_id(j))
    return max(ids) if ids else None  # type: ignore[type-var]


def _secs(a: str, b: str) -> float | None:
    try:
        fa = clock.parse_ts(a)
        fb = clock.parse_ts(b)
    except ValueError:
        return None
    return (fb - fa).total_seconds()


def queue_position(jobs: list[dict], job: int, workers: int = 1) -> str:
    """'position N of M queued, K running, ETA ~X min' for ``job``; '' if it is not live."""
    me = next((j for j in jobs if RR._job_id(j) == job), None)
    if me is None or me.get("status") not in _LIVE:
        return ""
    queued = sorted(
        i for j in jobs if j.get("status") == "queued" and (i := RR._job_id(j)) is not None
    )
    running = sum(1 for j in jobs if j.get("status") == "running")
    durs = sorted(
        d for j in jobs if j.get("status") == "done"
        and (d := _secs(str(j.get("started_at") or ""), str(j.get("finished_at") or ""))) is not None
        and d > 0
    )[:]  # fmt: skip
    median = durs[len(durs) // 2] if durs else 0.0
    if me.get("status") == "running":
        return f"running now ({running} running, {len(queued)} queued behind)"
    pos = queued.index(job) + 1
    out = f"position {pos} of {len(queued)} queued, {running} running"
    if median:
        waves = (pos - 1) // max(1, workers) + 1
        out += f", ETA ~{max(1, round(waves * median / 60))} min at {round(median / 60)} min/job"
    return out


def _workers(exe: str, where: Path) -> int:
    p = proc.capture([exe, "status"], cwd=where, timeout=RR._TIMEOUT_S)
    m = re.search(r"Workers:\s*\d+/(\d+)", p.stdout or "")
    return int(m.group(1)) if m else 1


@contextlib.contextmanager
def _enqueue_lock(where: Path):
    """Serialise the list-then-enqueue of concurrent callers on one machine and repo."""
    key = content_digest(str(W.repo_root(where)), "sha1", length=12)
    with fsio.file_lock(fsio.temp_root() / f"ddflow-roborev-enqueue-{key}.lock"):
        yield


#: What to do instead: `ddflow review` leaves the author's model out and asks the others.
_INSTEAD = (
    "the author never reviews itself. Review through `ddflow review <id> --gate standards`, which asks a "
    "reviewer of another model, or have a person name another model in .roborev.toml"
)


def _holder(state: State, repo: Path, where: Path) -> str:
    """Who works in the tree ``where``: the holder of the items it is of, "" for none or for several."""
    found = {
        it.lease.holder
        for it in state.items.values()
        if it.worktree and it.lease is not None and _is_tree(W.load_path(repo, it.worktree), where)
    }
    return found.pop() if len(found) == 1 else ""


def _is_tree(tree: Path | None, where: Path) -> bool:
    return tree is not None and tree.resolve() == where


def _author(where: Path, cfg: Config) -> str:
    """The model the author's session declared, "" when none is known. The author is the caller, or, for a
    gate's command, whose environment names no agent ([gates].scrub_env), the holder of the item this
    tree belongs to. A declared model outside the configured `[agent].family` is an old one (the rule of
    `api.review.tier`): nothing is then known to be the author's own model."""
    try:
        repo = W.repo_root(where)
        state = fold(EventLog(repo).read_all(), strict=False)
        agent = ENV.get("DDFLOW_AGENT") or _holder(state, repo, where)
    except (OSError, ValueError, W.GitError):
        return ""  # not known here: the gate's own check at the record stands
    model, family = L.open_session_model(state, agent) if agent else "", cfg.agent.family
    if model and family and _family(model, cfg) != _family(family, cfg):
        return ""
    return model


def _is_own(model: str, author: str, cfg: Config) -> bool:
    return is_author_model(model, author, cfg.agent.families)


def _another_family(agent: str, author: str, cfg: Config) -> bool:
    """Does the agent's name alone say another family than the author's reviews (codex, for a Claude
    author)? A router's (kilo) does not: the model it asks by default is its own setting. Nor does an
    agent of the author's family: which of its models it asks is not said."""
    who, mine = _family(agent, cfg), _family(author, cfg)
    return bool(who and mine and who != mine)


def _cannot_count(where: Path, author: str, cfg: Config) -> str:
    """Why a review started here could never clear the gate, "" when it may: the model roborev asks first
    is the author's own, or is said nowhere. A backup is asked only when the first could not answer."""
    if not author:
        return ""
    routes = ROUTES.configured(where)
    if routes.unread:
        return f"the roborev configuration {routes.unread}, so who reviews could not be told"
    if routes.first and all(_is_own(m, author, cfg) for m in routes.first):
        return f"{author}, the author's own model, is the one roborev asks first here"
    asked = routes.first_agents
    if not asked:
        return "no configuration says which agent reviews first here"
    if not routes.first and not any(_another_family(a, author, cfg) for a in asked):
        return f"no configuration says which model {', '.join(sorted(asked))} reviews with"
    return ""


def _not_own(r: Result, where: Path, author: str, cfg: Config) -> Result:
    """``r``, or no verdict at all when the author's own model gave it, or may have: a job whose record
    does not say which model ran, where that is not known to be another's."""
    if not author or r.outcome == "unavailable":
        return r
    routes = ROUTES.configured(where)
    if routes.unread:  # what ran cannot be told from it, and the gate refuses the record for it
        why = f"the roborev configuration {routes.unread}, so who reviewed is not known"
    elif r.reviewer and _is_own(r.reviewer, author, cfg):
        why = f"roborev reviewed with {r.reviewer}, the author's own model: {_INSTEAD}"
    elif not r.model_said and (
        any(_is_own(m, author, cfg) for m in routes.first)
        or not _another_family(r.reviewer, author, cfg)  # nor is today's configuration a proof
    ):
        why = f"the job does not say which model reviewed; it may be the author's own: {_INSTEAD}"
    else:
        return r
    return replace(r, outcome="unavailable", reason=why, reviewer="")


def run(where: Path, base: str, wait_s: int, author: str = "", cfg: Config | None = None) -> Result:
    exe = shutil.which("roborev")
    if not exe:
        return Result("unavailable", "roborev is not on PATH")
    head = _git(where, "rev-parse", "HEAD")
    mb = _git(where, "merge-base", base, "HEAD")
    if not head or not mb:
        return Result("unavailable", f"no merge-base of {base!r} and HEAD in {where}")
    if mb == head:
        return Result("unavailable", f"the branch has no commit ahead of {base!r}", sha=head)
    with _enqueue_lock(where):  # list + enqueue is one step, or two callers both enqueue
        jobs, rfailed = _list(exe, where)
        if rfailed:
            return Result(
                "unavailable", f"roborev's job list could not be read ({rfailed})", sha=head
            )
        job = _reusable_job(jobs, head, mb)
        if job is None:
            if why := _cannot_count(where, author, cfg or Config()):
                return Result("unavailable", f"nothing was sent: {why}, and {_INSTEAD}", sha=head)
            q = proc.capture([exe, "review", "--since", mb], cwd=where, timeout=RR._TIMEOUT_S)
            if q.error is not None or q.returncode != 0:
                why = q.error or (q.stderr or q.stdout).strip()[-200:] or f"exit {q.returncode}"
                return Result(
                    "unavailable", f"roborev could not enqueue the range review: {why}", sha=head
                )
            job = _pluck_job_id(q.stdout + q.stderr)
            if job is None:
                # the enqueue named no id in words: only a POST-enqueue list knows it. The
                # PRE-enqueue list must NOT answer here -- a stale failed record for the same
                # head would beat the just-enqueued job (a confirmed finding).
                jobs, rfailed = _list(exe, where)
                if rfailed:
                    return Result(
                        "unavailable",
                        f"roborev's job list could not be read ({rfailed})",
                        sha=head,
                    )
                job = _find_job(jobs, where, head, q.stdout + q.stderr)
    return _collect(exe, where, job, head, wait_s)


def run_job(where: Path, job: int, wait_s: int) -> Result:
    """Collect an already-enqueued job by id (the re-run of a standards gate that was left
    `unavailable` with a pending job), without enqueueing anything."""
    exe = shutil.which("roborev")
    if not exe:
        return Result("unavailable", "roborev is not on PATH", job=job)
    jobs, failed = _list(exe, where)
    if failed:
        return Result("unavailable", f"roborev's job list could not be read ({failed})", job=job)
    me = next((j for j in jobs if RR._job_id(j) == job), None)
    if me is None:
        return Result("unavailable", f"roborev has no job {job} in this repository", job=job)
    sha = str(me.get("git_ref") or "").rsplit("..", 1)[-1]
    return _collect(exe, where, job, sha, wait_s)


def _collect(exe: str, where: Path, job: int | None, head: str, wait_s: int) -> Result:
    if job is None:
        return Result("unavailable", "roborev enqueued the review but named no job", sha=head)
    jobs, _read_failed = _list(exe, where)
    where_in_queue = queue_position(jobs, job, _workers(exe, where))
    if where_in_queue:
        print(f"roborev job {job}: {where_in_queue}", file=sys.stderr)
    suffix = f" [{where_in_queue}]" if where_in_queue else ""
    rerun = f"PENDING-RERUN job {job}: collect it with `python -m ddflow.services.roborev_branch --job {job}`"
    if wait_s <= 0:
        return Result(
            "unavailable",
            f"job {job} enqueued, not waited for{suffix}: `roborev wait --job {job}`; {rerun}",
            job,
            head,
            pending_rerun=True,
        )
    # The ONE truthful waiter: `roborev wait --job` of an unfinished job cannot tell live
    # from gone, so the gate's wait is `roborev.wait_job` (the poll of the job list),
    # mapped onto this module's Result. No on_tick: this runs as the gate command's child,
    # and its parent (the gate runner) already renews the lease on its own side.
    out = RR.wait_job(where, job, wait_s)
    if out.live:
        now = queue_position(_list(exe, where)[0], job, _workers(exe, where))
        return Result(
            "unavailable",
            f"{out.note}{f' [{now}]' if now else ''}. {rerun}",
            job, head, pending_rerun=True,
        )  # fmt: skip
    if out.review is None or out.unjudged:
        return Result("unavailable", out.note, job, head, out.text)
    missing = (
        ""
        if out.text
        else "(the review body could not be read: `roborev show --job` brought no text)"
    )
    # `roborev wait` exits 1 on ANY finding, including a review that names no CONFIRMED
    # defect (its only findings are notes/refuted/theoretical); read the severity before
    # saying "findings" -- recording the gate `failed` over such a text overstates it
    # (B2bd9e8b715).
    clean = not out.note or _no_confirmed_defect(out.text)
    return Result(
        "clean" if clean else "findings",
        "" if clean else (out.note or missing),
        job,
        head,
        out.text,
        reviewer=out.review.reviewer,
        model_said=bool(out.review.model),
    )


def _no_confirmed_defect(text: str) -> bool:
    """Does roborev's review body name NO confirmed defect? Its words are 'no CONFIRMED
    defects' when the only findings are notes/THEORETICAL/refuted -- a LOW note still makes
    `roborev wait` exit 1, but it is a note, not a defect. Read that verdict CLEAN only
    when the body also carries no confirmed defect finding (B2bd9e8b715)."""
    lowered = text.casefold()
    if "no confirmed defect" not in lowered and "no issues found" not in lowered:
        return False
    return not _has_confirmed_finding(text)


# roborev writes a finding's severity at the HEAD of its line AND follows it with a header
# delimiter -- a numbered defect `**1. high (CONFIRMED) — ...**`, a bullet `- medium: ...`,
# or an inline `high — ...` -- and `low` is its NOTE class ('minor improvement, no immediate
# functional impact'), deliberately absent. Both anchors matter: the line head separates a
# finding from prose (`the high water mark`), and the delimiter (a verdict `(`, a `:`, or a
# dash, in any of the hyphen/en-dash/em-dash spellings) separates a finding from a wrapped
# prose word that happens to start a line (`high water mark`).
_DEFECT_HEAD = re.compile(
    r"(?m)^[ \t]*(?:\*\*\s*[0-9]+[.):]\s*|[-*]\s+)?"
    r"(critical|high|medium)(?=\s*[:(\u2013\u2014-])"
    r"(?P<neg>\s*\((?:theoretical|refuted)\))?",
    re.IGNORECASE,
)


def _has_confirmed_finding(text: str) -> bool:
    """A confirmed defect among the findings: a finding whose header carries a defect
    severity (critical|high|medium) and whose own verdict is not (THEORETICAL)/(REFUTED).
    `low` is a NOTE, not a defect, so a LOW-only review is exactly the clean verdict this
    fix must stop recording `failed` over (B2bd9e8b715)."""
    return any(m.group("neg") is None for m in _DEFECT_HEAD.finditer(text))


def _findings_summary(text: str) -> str:
    """The `--reason` the printed gate-record line carries for a findings verdict: the
    review's first line, or the named placeholder the operator fills in (gate record
    refuses a failed outcome with no reason)."""
    return next((ln.strip() for ln in text.splitlines() if ln.strip()), "") or "<findings summary>"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="roborev_branch", description=__doc__.split("\n")[0])
    ap.add_argument("--base", default="")
    ap.add_argument("--wait-s", type=int, default=None)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--job", type=int, default=None, help="collect this existing job (re-run)")
    a = ap.parse_args(argv)
    where = Path(a.repo).resolve()
    wait_s, base = a.wait_s, a.base
    cfg = Config.load(where)
    if wait_s is None or not base:
        wait_s = cfg.gates.standards_wait_s if wait_s is None else wait_s
        base = base or cfg.worktree.base_ref or W.default_branch(W.repo_root(where))
    author = _author(where, cfg)
    found = (
        run_job(where, a.job, wait_s)
        if a.job is not None
        else run(where, base, wait_s, author, cfg)
    )
    r = _not_own(found, where, author, cfg)
    print(f"standards: {r.outcome}" + (f" -- {r.reason}" if r.reason else ""))
    if r.sha:
        print(f"reviewed_sha: {r.sha} (record with `gate record --reviewed-sha {r.sha}`)")
    if r.job is not None:
        print(f"roborev job: {r.job}")
    if r.reviewer:
        hint = (
            ""
            if family_for(r.reviewer, cfg.agent.families)
            or family_name_of(r.reviewer, cfg.agent.families)
            else (
                f"\nfamily: unrecognised for {r.reviewer!r}; a gate record with this --model is "
                f"refused as an unknown reviewer. Map its name to a family under "
                f"[agent].families in the config, or record the underlying model's name."
            )
        )
        print(
            f"reviewer: {r.reviewer} (the model roborev ran the job with, else its agent; pass it as --model)"
            + hint
        )
        verdict = "passed" if r.outcome == "clean" else "failed"
        if r.outcome in ("clean", "findings"):
            if r.outcome == "findings":
                # `--reason=<value>`, not `--reason <value>`: a value that starts with a
                # dash must stay attached, or the parser reads it as another flag.
                print(
                    f"record: ddflow gate record <id> standards --outcome failed "
                    f"--reviewed-sha {r.sha} --model {r.reviewer} "
                    f"--reason={shlex.quote(_findings_summary(r.text))}"
                )
            else:
                print(
                    f"record: ddflow gate record <id> standards --outcome {verdict} "
                    f"--reviewed-sha {r.sha} --model {r.reviewer}"
                )
    if r.pending_rerun:
        print(f"standards-pending-rerun: job {r.job}")
    if r.text:
        print(r.text)
    return r.exit


if __name__ == "__main__":
    sys.exit(main())
