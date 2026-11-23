"""`ddflow roadmap review full | collect | stop`: the AGENT half of a review pass (RR-run,
D-roadmap-review-modes).

* `full`     prepares a run (`roadmap_prepare`) and dispatches one READ-ONLY reviewer per slice with
             the operator's launcher (`[roadmap].reviewer_launch`, machine-local only), or, with no
             launcher, prints each slice's brief for the lead to hand to a reviewer. Within the pass
             budget (`max_reviewers`); a `STOP` file in the run directory, or `[roadmap].mode = off`,
             starts nothing;
* `collect`  reads the findings files the reviewers wrote, validates them TOGETHER with
             `services.roadmap_review.check` (so all proposed edges are checked as one set), files what
             passes as PROPOSALS (never applied) and, once every slice has answered, records
             `cadence.ran roadmap_full_review`;
* `stop`     writes the run's `STOP` file: nothing more is launched, and the running reviewers are
             listed so they can be ended where they were started.

A reviewer cannot change the queue: it is told to write only its findings file, and everything it
files is a proposal that waits for the operator.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..infra import fsio
from ..services import phase_start as PH
from ..services.roadmap_review import classes as C
from ..services.roadmap_review import prepare as PP
from ..services.roadmap_review import run as RUN
from ..services.roadmap_review import runs as RN
from ..services.roadmap_review import snapshot as S
from . import roadmap_apply as RA
from . import roadmap_prepare as RP
from ._base import _load
from .jobs import job_detach

KIND = "roadmap.review"
PASS = "roadmap_full_review"


def _manifest(root: Path) -> dict[str, Any] | str:
    try:
        return json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"{root} holds no readable manifest.json ({type(exc).__name__}): prepare a run first"


def _launcher(cfg) -> tuple[str, str]:
    """``(template, why not)``: the launcher template, or "" and why it may not be used. Only the
    machine-local layers may supply it: a committed file must not be able to start a program."""
    template = cfg.roadmap.reviewer_launch.strip()
    if not template:
        return "", ""
    source = cfg.sources.get("roadmap.reviewer_launch", "default")
    if source not in ("local", "env"):
        return "", (
            f"[roadmap].reviewer_launch comes from the {source} layer: it starts a program, so it "
            "is read only from the machine-local layer (`ddflow config --local`) or the environment"
        )
    try:
        RUN.check_template(template)
    except RUN.TemplateProblem as exc:
        return "", f"[roadmap].reviewer_launch: {exc}"
    return template, ""


def _values(root: Path, run: str, step: RUN.Step) -> dict[str, str]:
    return {
        "brief": str(root / step.brief),
        "findings": str(root / step.findings),
        "slice": step.slice,
        "run": run,
        "dir": str(root),
        "stop": str(root / RUN.STOP),
    }


def _dispatch(repo: Path, cfg, agent: str, root: Path, run: str, man: dict, template: str) -> dict:
    """Launch what the plan says (or plan only): the dispatch record of the run."""
    steps = RUN.dispatch_plan(
        man, can_launch=bool(template), max_reviewers=cfg.roadmap.max_reviewers,
        stopped=(root / RUN.STOP).exists(),
    )  # fmt: skip
    launched, left = [], []
    (root / RUN.LOGS).mkdir(exist_ok=True)
    for st in steps:
        if not st.launch:
            left.append({"slice": st.slice, "why": st.why, "brief": str(root / st.brief),
                         "findings": str(root / st.findings)})  # fmt: skip
            continue
        if (root / RUN.STOP).exists():  # the kill switch is read before EVERY start
            left.append({"slice": st.slice, "why": "the run was stopped (STOP file)"})
            continue
        cmd = RUN.launch_command(
            template, _values(root, run, st), timeout_s=cfg.roadmap.reviewer_timeout_s
        )
        out = job_detach(repo, "", cmd, cwd=str(repo), log_file=str(root / RUN.LOGS / f"{st.slice}.log"),
                         agent=agent)  # fmt: skip
        if out.exit == O.OK:
            launched.append({"slice": st.slice, "job": out.data.get("id", ""),
                             "pid": out.data.get("pid"), "log": out.data.get("log", "")})  # fmt: skip
        else:
            left.append({"slice": st.slice, "why": f"did not start: {out.reason}"})
    record = {"run": run, "launched": launched, "not_launched": left}
    fsio.atomic_write(root / RUN.DISPATCH, PP.dumps(record))
    return record


def full(repo: Path, args: dict[str, Any], agent: str = "") -> O.Outcome:
    _log, cfg, _st = _load(repo, agent)
    if cfg.roadmap.mode == "off":
        return O.nothing(KIND, "roadmap review is off ([roadmap].mode = off)", action="full")
    template, why = _launcher(cfg)
    if why:
        return O.refused(KIND, why, action="full")
    if args.get("dry_run"):
        template = ""  # the run is prepared and the plan printed; nothing is started
    out = RP.prepare(repo, args, agent)
    if out.exit != O.OK:
        return O.Outcome(
            kind=KIND, data={**out.data, "action": "full"}, exit=out.exit, reason=out.reason
        )
    root, run = Path(out.data["dir"]), out.data["run"]
    man = _manifest(root)
    if isinstance(man, str):
        return O.failed(KIND, man, action="full")
    record = _dispatch(repo, cfg, agent, root, run, man, template)
    data = {**out.data, "action": "full", **record}
    n, left = len(record["launched"]), len(record["not_launched"])
    how = (
        "started" if template else "prepared (no launcher: hand each brief to a read-only reviewer)"
    )
    return O.Outcome(
        kind=KIND, data=data, exit=O.OK,
        reason=f"run {run}: {n} reviewer(s) {how if n else 'not started'}, {left} left for the lead; "
        f"when they have written findings/<slice>.json: `ddflow roadmap review collect {run}`",
    )  # fmt: skip


def stop(repo: Path, args: dict[str, Any], agent: str = "") -> O.Outcome:
    _log, cfg, _st = _load(repo, agent)
    run = str(args.get("id") or "")
    root = RP._run_dir(repo, cfg, run) if run else None
    if root is None or not (root / "manifest.json").is_file():
        return O.refused(
            KIND, f"no prepared run {run!r}: `ddflow roadmap review list`", action="stop"
        )
    fsio.atomic_write(root / RUN.STOP, f"stopped by {agent or 'a person'}\n")
    try:
        running = json.loads((root / RUN.DISPATCH).read_text(encoding="utf-8")).get("launched", [])
    except (OSError, ValueError):
        running = []
    return O.Outcome(
        kind=KIND, exit=O.OK,
        data={"action": "stop", "run": run, "running": running},
        reason=f"run {run} stopped: nothing more will start; {len(running)} launched reviewer(s) "
        "keep running until ended where they were started",
    )  # fmt: skip


def _read_slices(
    root: Path, man: dict, cfg
) -> tuple[list[dict], list[dict], list[tuple[str, int]]]:
    """``(findings, slice reports, sizes)``: every slice's findings, tagged, in manifest order."""
    cap = cfg.roadmap.check_max_bytes
    findings: list[dict] = []
    reports: list[dict] = []
    sizes: list[tuple[str, int]] = []
    for d in man["domains"]:
        path, name = root / d["findings"], d["domain"]
        rep = {"slice": name, "state": "missing", "findings": 0, "dropped_over_cap": 0}
        reports.append(rep)
        try:
            with path.open("rb") as fh:  # never more than the cap plus one byte, whatever the size
                raw = fh.read(cap + 1 if cap else -1)
        except OSError:
            continue
        if cap and len(raw) > cap:
            rep["state"] = f"invalid: larger than [roadmap].check_max_bytes ({cap} bytes)"
            continue
        parsed = RUN.parse_findings(
            raw.decode("utf-8", "replace"), max_findings=cfg.roadmap.max_findings
        )
        if isinstance(parsed, str):
            rep["state"] = f"invalid: {parsed}"
            continue
        kept, over = parsed
        rep.update(state="read", findings=len(kept), dropped_over_cap=over)
        findings += [{**f, "slice": name} if isinstance(f, dict) else f for f in kept]
        sizes.append((name, len(kept)))
    return findings, reports, sizes


def _tail(data: dict[str, Any], missing: list[str], dry: bool) -> str:
    if data["recorded"]:
        return "the pass is recorded"
    if missing:
        return (
            f"{len(missing)} slice(s) have not answered ({', '.join(missing[:6])}): the pass stays due; "
            "collect again later, or `--yes` to record it anyway"
        )
    return "nothing recorded (dry run)" if dry else "nothing recorded"


def _record(log, run: str, reports, missing, filed, problems, findings, phase: str = "") -> None:
    """Record the pass: `roadmap_full_review` for a whole-queue run, `phase_review:<phase>` for a
    run scoped to one phase (RR-phase-start), each with the same evidence."""
    ev = {"run": run, "slices": len(reports), "missing": missing, "proposals_filed": filed,
          "problems": len(problems), "findings": findings, "phase": phase}  # fmt: skip
    text = f"collected {run}: {len(filed)} proposal(s) filed"
    log.append(
        "cadence.ran", PH.cadence_name(phase) if phase else PASS, {"result": text, "evidence": ev}
    )


def _collected(st, run: str, phase: str) -> bool:
    """Was this run's pass already recorded?"""
    if not phase:
        return any(r["run"] == run for r in RN.runs(st) if r["subject"] == RN.FULL)
    return any(
        r.get("evidence", {}).get("run") == run for r in st.cadences.get(PH.cadence_name(phase), [])
    )


def collect(repo: Path, args: dict[str, Any], agent: str = "") -> O.Outcome:
    log, cfg, st = _load(repo, agent)
    run = str(args.get("id") or "")
    if not run:
        return O.failed(
            KIND,
            "collect needs a run id (`ddflow roadmap review full` prints it)",
            action="collect",
        )
    man = _manifest(RP._run_dir(repo, cfg, run))
    if isinstance(man, str):
        return O.refused(KIND, man, action="collect")
    phase = str(man.get("phase") or "")
    if _collected(st, run, phase):
        return O.nothing(KIND, f"run {run} was already collected", action="collect", run=run)
    findings, reports, sizes = _read_slices(RP._run_dir(repo, cfg, run), man, cfg)
    rep = RA.check_findings(cfg, st, S.snapshot(st), findings)
    # A reviewer's finding is ALWAYS a proposal: one that claims a mechanical class on the allow-list
    # (a kind the check does not downgrade) is filed as a proposal too, never dropped, never applied.
    wanted = [{**f, "class": C.CLS_PROPOSAL} for f in rep.accepted if f["class"] != C.CLS_SKIPPED]
    new, known = RA._partition(st, wanted)
    dry = bool(args.get("dry_run"))
    filed = [] if dry else RA._file_proposals(repo, new, agent)
    problems = [{**p.as_dict(), "slice": RUN.slice_of(p.index, sizes)} for p in rep.problems]
    missing = [r["slice"] for r in reports if r["state"] != "read"]
    data = {
        "action": "collect", "run": run, "slices": reports, "missing": missing, "problems": problems,
        "by_code": dict(sorted(rep.as_dict()["by_code"].items())), "dry_run": dry, "recorded": False,
        "proposals": [{"key": f["key"], "kind": f["kind"], "ids": f["ids"], "detail": f["detail"]} for f in new],
        "proposals_filed": filed, "proposals_known": len(known) + len(rep.dropped),
    }  # fmt: skip
    if (not missing or bool(args.get("yes"))) and not dry:
        _record(log, run, reports, missing, filed, problems, len(findings), phase)
        data["recorded"] = True
    shown = len(new) if dry else len(filed)
    return O.Outcome(
        kind=KIND, data=data, exit=O.OK,
        reason=f"run {run}: {sum(r['findings'] for r in reports)} finding(s) read, {len(rep.accepted)} accepted, "
        f"{len(problems)} refused by the check, {shown} proposal(s) {'would be ' if dry else ''}filed "
        f"({data['proposals_known']} already known); {_tail(data, missing, dry)}",
    )  # fmt: skip
