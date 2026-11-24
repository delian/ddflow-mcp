"""The facts that ask git: how much changed since a baseline (SJ-facts).

`churn_lines` is lines added plus deleted between a baseline commit and HEAD over some globs, minus the
configured exclusions (`[scheduler].facts_churn_exclude`: lockfiles, generated output); `files_touched` is
how many files changed over the globs. The baseline (`since`) is the commit of the job's last run, a
number of days back, or a commit. Both read COMMITTED history only: the same HEAD gives the same value,
whatever the working tree holds. git failing, no baseline, or the call cap reached is UNAVAILABLE -- never
zero (r-unavailable-not-pass). Every git call goes through `FactCtx.run_git` (the Git port, counted,
cached, capped).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from ..core import clock
from .jobfacts import (
    FACTS,
    GITCOST,
    INT,
    Arg,
    FactCtx,
    FactDef,
    FactValue,
    unavailable,
)

DAY_S = clock.AGE_UNITS["days"][0]
_DAYS = re.compile(r"(\d+)d")
_SHA = re.compile(r"[0-9a-fA-F]{7,64}")

_CAPPED = "the git call cap ([scheduler].facts_max_git_calls) was reached"


def _pathspec(globs: Iterable[str], exclude: Iterable[str]) -> list[str]:
    include = [f":(glob){g}" for g in globs if g] or ["."]
    return ["--", *include, *(f":(glob,exclude){g}" for g in exclude if g)]


def _head(ctx: FactCtx) -> tuple[str, str]:
    """``(HEAD commit, why not)``."""
    got = ctx.run_git("rev-parse", "--verify", "--quiet", "HEAD")
    if got is None:
        return "", _CAPPED if ctx.git_capped() else "git could not read HEAD"
    return got.out.strip(), ""


def _before(ctx: FactCtx, epoch: float) -> tuple[str, str]:
    """The newest commit at or before ``epoch`` on HEAD, or the empty tree when history is younger
    (everything counts); ``(commit, why not)``."""
    got = ctx.run_git("rev-list", "-1", f"--before={int(epoch)}", "HEAD")
    if got is None:
        return "", _CAPPED if ctx.git_capped() else "git could not walk the history"
    if got.out.strip():
        return got.out.strip(), ""
    empty = ctx.run_git("hash-object", "-t", "tree", "--stdin", input="")
    if empty is None:
        return "", _CAPPED if ctx.git_capped() else "git could not name the empty tree"
    return empty.out.strip(), ""


def baseline(ctx: FactCtx, since: str) -> tuple[str, str]:
    """The commit a change is counted from, as ``(commit, why not)``: ``last_run`` (the sha the job's
    last run recorded, else the commit current at that run's time), ``<N>d`` (the commit N days
    back) or a commit id."""
    since = str(since or "last_run")
    if since == "last_run":
        runs = ctx.st.cadences.get(ctx.job.id, []) if ctx.job is not None else []
        if ctx.job is None:
            return "", "since=last_run needs a job"
        if not runs:
            return "", f"job {ctx.job.id} never ran: there is no baseline"
        last = runs[-1]
        sha = str((last.get("evidence") or {}).get("sha", "") or "")
        if _SHA.fullmatch(sha):
            return _verify(ctx, sha)
        at = clock.epoch(str(last.get("at", "")), default=0.0)
        return _before(ctx, at) if at else ("", "the last run has no readable time")
    if m := _DAYS.fullmatch(since):
        return _before(ctx, ctx.now - int(m.group(1)) * DAY_S)
    if _SHA.fullmatch(since):
        return _verify(ctx, since)
    return "", f"since must be last_run, <N>d or a commit id, got {since!r}"


def _verify(ctx: FactCtx, sha: str) -> tuple[str, str]:
    got = ctx.run_git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
    if got is None:
        return "", _CAPPED if ctx.git_capped() else f"commit {sha} is not in this repository"
    return got.out.strip(), ""


def _diff(ctx: FactCtx, since: str, flags: list[str], spec: list[str]) -> tuple[Any | None, str]:
    base, why = baseline(ctx, since)
    if not base:
        return None, why
    head, why = _head(ctx)
    if not head:
        return None, why
    got = ctx.run_git("diff", *flags, "--no-renames", base, head, *spec)
    if got is None:
        return None, _CAPPED if ctx.git_capped() else "git diff failed"
    return got, ""


def churn_lines(ctx: FactCtx, args: dict[str, Any]) -> FactValue:
    got, why = _diff(
        ctx,
        args["since"],
        ["--numstat"],
        _pathspec(args["globs"], ctx.cfg.scheduler.facts_churn_exclude),
    )
    if got is None:
        return unavailable(why)
    total = 0
    for line in got.out.splitlines():
        added, _sep, rest = line.partition("\t")
        deleted = rest.partition("\t")[0]
        if added.isdigit() and deleted.isdigit():  # a binary file reads "-" "-": no lines
            total += int(added) + int(deleted)
    return FactValue(total)


def files_touched(ctx: FactCtx, args: dict[str, Any]) -> FactValue:
    got, why = _diff(ctx, args["since"], ["--name-only"], _pathspec(args["globs"], ()))
    if got is None:
        return unavailable(why)
    return FactValue(len([p for p in got.out.splitlines() if p.strip()]))


_ARGS = (
    Arg("since", "str", "last_run", "the baseline: last_run, <N>d or a commit id"),
    Arg("globs", "list", [], "path globs the count is limited to; empty is the whole tree"),
)

FACTS.register(
    FactDef(
        "churn_lines",
        INT,
        "lines added plus deleted since the baseline over the globs, lockfiles and generated paths left out",
        churn_lines,
        _ARGS,
        GITCOST,
    )
)
FACTS.register(
    FactDef(
        "files_touched",
        INT,
        "how many files changed since the baseline over the globs",
        files_touched,
        _ARGS,
        GITCOST,
    )
)
