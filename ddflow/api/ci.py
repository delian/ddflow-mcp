"""`ddflow ci run|status`: the CI parity gate's command (D-ci-parity)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import Config
from ..core import outcome as O
from ..services import ci as CI
from ..services import leasekeep as LK
from ..services import mainwatch as MW
from ..services.ci import guards as GD
from ..services.ci import outlog as OL
from ..services.ci import owner as OW
from ..services.ci import tree_guards as TG
from ..services.logview import view_events
from ._base import _load
from ._dedupe import Answer
from .knowledge import bug_found

#: The run record's keys `ci.result` carries (additive fields; old events have none).
RUN_FIELDS = ("base_sha", "tested_sha", "tree", "scope")
#: The `scope` a re-run of a failed post-merge check is recorded with (counted per failing sha).
RECONFIRM_SCOPE = "reconfirm"


def _record(
    log, stage: str, res: CI.Result, subject: str = "ci", output_log: str = "", scope: str = ""
) -> None:
    log.append(
        "ci.result",
        subject,
        {
            "stage": stage,
            "status": res.status,
            "ok": res.ok,
            "sha": res.sha,
            "checks": [{"id": c.id, "ok": c.ok, "detail": c.detail[:300]} for c in res.checks],
            **({"output_log": output_log} if output_log else {}),
            # What the run tested and where it started (CL-run-events); absent for a result
            # that recorded no run (a hook's `ci record`), and for events older than the field.
            **{k: v for k, v in res.run.items() if k in RUN_FIELDS},
            **({"scope": scope} if scope else {}),
        },
    )


def lease_tick(log, cfg, st, item: str) -> tuple[Callable[[], None], float] | None:
    """``tick`` for `CI.run`: renews the caller's own lease on ``item`` every
    `[lease].heartbeat_s` while the command runs (DX-long-op-renew). None when it holds none."""
    every = float(max(1, cfg.lease.heartbeat_s))
    tick = LK.ticker(log, cfg, st.items.get(item), every) if item else None
    return (tick, every) if tick else None


def file_failures(
    repo: Path,
    res: CI.Result,
    *,
    stage: str,
    agent: str = "",
    owner: tuple[str, str] = ("", ""),
    branch: str = "",
) -> tuple[list[str], dict[str, str]]:
    """A bug and its fix task per failing check and branch, once while the bug is open.
    Returns the bug ids this call filed, and the fix task of each that got one.
    ``owner`` is ``(item, landed sha)``: the item whose landing broke the base, carried by each bug
    with a bounded tail of the failing check (CL-run-events)."""
    _log, cfg, st = _load(repo, agent)
    branch = MW.base_branch(repo, cfg, branch or getattr(st.items.get(owner[0]), "base", ""))
    scope = MW.bug_scope(repo, branch)
    filed: list[str] = []
    fixes: dict[str, str] = {}
    failing = [c for c in res.checks if not c.ok]
    for c in failing:
        if any(st.bugs[bid].open for bid in scope.filings(st, cfg, c.id)):
            continue
        bid = scope.filing_id(st, cfg, c.id, res.sha)
        out = bug_found(
            repo,
            id=bid,
            title=f"{stage} CI check failed: {c.id}",
            summary=(
                f"The CI check {c.id!r} fails on {branch} at {res.sha[:12] or 'the base'} ({stage}). "
                f"{c.detail}\nRun `ddflow ci run` to see it."
            ),
            severity="high",
            answer=Answer(relation="new"),
            agent=agent,
            item=owner[0],
            test_base=scope.branch,
            evidence=_owner_evidence(owner, c),
        )
        if out.ok:
            filed.append(bid)
            if out.data.get("fix_task"):
                fixes[bid] = out.data["fix_task"]
    return filed, fixes


def _owner_evidence(owner: tuple[str, str], check: CI.Check) -> str:
    """What the filed bug keeps of who broke main and how: the landing and a bounded tail."""
    who = f"landed as {owner[1][:12]} by {owner[0]}; " if owner[0] else ""
    return f"{who}failing check {check.id!r}: {OW.tail(check.detail)}"


def _canary_run(mode: str, cfg: Config, command: str) -> tuple[str, bool]:
    """Whether CI.run must re-resolve a default full command in its scratch tested tree."""
    scratch = mode == "full" and not cfg.ci.command.strip()
    return ("" if scratch else command), scratch


def _run_check(
    repo: Path, *, sha: str, item: str, agent: str, since: str, reconfirm: bool
) -> tuple[Any, CI.Result | None, str]:
    """Run the post-merge check on ``sha`` and record it: ``(log and state, result)``; the
    result is None when nothing was to run; the last is the kept output log. ``reconfirm``: exactly ``sha``, scope `reconfirm`."""
    log, cfg, st = _load(repo, agent)
    since = since or (f"{sha}^" if sha else "")
    mode = cfg.ci.on_merge
    cmd, _why = CI.main_command(repo, cfg)
    if not cmd:
        return (
            (log, st),
            None,
            "",
        )  # no CI command in this project: nothing to check, nothing to claim
    run_command, default_full = _canary_run(mode, cfg, cmd)
    res = CI.run(
        repo, cfg, ref=sha or "HEAD",
        # Re-resolve a default full command against the scratch tree CI.run actually tests;
        # main_command's checkout-specific composition belongs to status/pre-push only.
        command=run_command, changed_from=since, full=default_full,
        tick=lease_tick(log, cfg, st, item), base=sha if reconfirm else "",
    )  # fmt: skip
    if reconfirm and not res.sha:
        res.sha = sha  # a run that could not start is still a try ON this commit
    kept = (
        OL.keep(repo, cfg, res.output, subject=item, kind=OL.MERGE_KIND)
        if OL.wanted(cfg, res.ok, res.output)
        else ""
    )
    _record(log, "merge", res, item or "ci", kept, RECONFIRM_SCOPE if reconfirm else "")
    return (log, st), res, kept


def recheck_after_merge(repo: Path, *, sha: str, item: str = "", agent: str = "") -> dict:
    """Re-run the failed post-merge check on exactly ``sha`` (merged with itself, not with the
    moved base), recorded with scope ``reconfirm`` so the tries can be counted
    (MR-red-confirm-before-enforce). It files nothing: the red it re-checks has its bug.
    ``{}`` when no check is configured."""
    mode = _load(repo, agent)[1].ci.on_merge
    if mode == "off" or mode not in CI.ON_MERGE_MODES:
        return {}  # the post-merge check is switched off (or unreadable): nothing to re-run
    _held, res, _kept = _run_check(repo, sha=sha, item=item, agent=agent, since="", reconfirm=True)
    if res is None:
        return {}
    return {
        "status": res.status,
        "failed": [c.id for c in res.checks if not c.ok],
        **({"why": res.reason} if res.status != "passed" else {}),
    }


def check_after_merge(
    repo: Path, *, sha: str = "", item: str = "", agent: str = "", since: str = ""
) -> dict:
    """`[ci].on_merge`: run the CI command on the base a merge just landed on, record the
    result and file the failures. Never raises into the merge: it already landed.
    Returns what to say about it ({} when nothing ran). ``since`` is the base the merge started
    from: the tripwire hooks run on that range, not over every file. Without it the range is the
    merge commit's first parent up to it: a caller that does not know where the merge began still
    gives the hooks a range, never every commit not yet on origin (B-ci-gitleaks-pushed-range)."""
    mode = _load(repo, agent)[1].ci.on_merge
    if mode == "off":
        return {}
    if mode not in CI.ON_MERGE_MODES:
        modes = " | ".join(CI.ON_MERGE_MODES)
        return {"status": "unavailable", "why": f"[ci].on_merge={mode!r}: {modes}"}
    (log, st), res, kept = _run_check(
        repo, sha=sha, item=item, agent=agent, since=since, reconfirm=False
    )
    if res is None:
        return {}
    owner = OW.owner_of(repo, view_events(log), sha) if res.status == "failed" else ("", "")
    if not owner[0] and item in st.items:  # the caller says whose merge this is
        owner = (item, sha)
    filed, fixes = (
        ([], {})
        if res.status != "failed"
        else file_failures(repo, res, stage="merge", agent=agent, owner=owner)
    )
    return {
        "status": res.status,
        "failed": [c.id for c in res.checks if not c.ok],
        "bugs": filed,
        "fix_tasks": fixes,
        **({"why": res.reason} if res.status != "passed" else {}),
        **({"output_log": kept} if kept else {}),
    }


def record(
    repo: Path, *, stage: str, ok: bool, sha: str = "", report: str = "", agent: str = ""
) -> O.Outcome:
    """`ddflow ci record`: write down a CI outcome that ran elsewhere (the pre-push hook).
    `report` is the file holding the pre-commit output, parsed for the failing checks."""
    if stage not in ("gate", "merge", "pre-push", "schedule"):
        return O.refused(
            "ci.record", f"unknown stage {stage!r}: gate | merge | pre-push | schedule"
        )
    log, _cfg, _st = _load(repo, agent)
    checks: list[CI.Check] = []
    if report:
        try:
            checks = CI.parse_checks(Path(report).read_text("utf-8", errors="replace"))
        except OSError as e:
            return O.failed("ci.record", f"cannot read the report {report!r}: {e}")
    res = CI.Result("passed" if ok else "failed", checks=checks, sha=sha)
    _record(log, stage, res)
    return O.ok(
        "ci.record", stage=stage, status=res.status, failed=[c.id for c in checks if not c.ok]
    )


def status(repo: Path, *, agent: str = "") -> O.Outcome:
    """What `ci run` would execute here, and whether it can."""
    _log, cfg, _st = _load(repo, agent)
    cmd, why = CI.resolve_command(repo, cfg)
    missing = CI.tool_missing(cmd) if cmd else ""
    data = {
        "command": cmd,
        "base": cfg.ci.base or "(default branch)",
        "timeout_s": cfg.ci.timeout_s,
        "available": bool(cmd) and not missing,
        "why": why or (f"{missing!r} is not installed" if missing else ""),
    }
    return O.ok("ci.status", **data)


def guards(repo: Path, *, where: Path | None = None, agent: str = "") -> O.Outcome:
    """`ddflow ci run --list-guards`: the guard tier of ``where`` (default ``repo``), what each
    test file cost (the durations of ``repo``), why it is in and what the budget left out."""
    _log, cfg, _st = _load(repo, agent)
    tree = Path(where or repo)
    said = TG.summary(cfg, tree)
    got = GD.tier(cfg, tree, repo=repo, tree_files=said["files"])
    return O.ok(
        "ci.guards",
        lines=GD.listing(got) + TG.listing(cfg, tree, said),
        tier=[{"path": g.path, "why": g.why, "seconds": g.seconds} for g in got.guards],
        excluded=[{"path": p, "why": m} for p, m in got.left_out],
        tree_guards=said,
        **got.evidence(),
    )
