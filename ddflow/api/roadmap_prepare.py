"""`ddflow roadmap review prepare`: write the files a read-only review run works from
(RR-prepare, D-roadmap-review-modes).

Reads the queue, splits the open work into slices (`services.roadmap_review.prepare`), and writes the
run directory `<[roadmap].reviews_dir>/<run-id>/` -- a git-ignored, machine-local place -- with one
data file and one rendered brief per slice, the decisions and rules, the open bugs, an index of every
open item and a manifest. It changes nothing in the queue. The reviewers it prepares for write only
into the run's `findings/` directory (`RR-run` launches them; `roadmap review check` validates what
they wrote).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.digest import content_digest
from ..core import outcome as O
from ..infra import fsio
from ..services import prompts as P
from ..services.roadmap_review import prepare as PP
from ..services.roadmap_review import snapshot as S
from ._base import _load

KIND = "roadmap.review"


def _decisions(st) -> list[dict[str, Any]]:
    return [
        {
            "id": d.id,
            "title": d.title,
            "status": d.status,
            "globs": list(d.globs),
            "text": "\n".join(x for x in (d.context, d.decision, d.consequences) if x),
        }
        for d in sorted(st.decisions.values(), key=lambda d: d.id)
        if d.live
    ]


def _rules(st) -> list[dict[str, Any]]:
    return [
        {
            "id": r.id,
            "title": r.fields.get("title", ""),
            "enforcement": r.fields.get("enforcement", ""),
            "globs": list(r.fields.get("globs") or []),
            "text": str(r.fields.get("body", "")),
        }
        for r in sorted(st.defs.values(), key=lambda r: r.id)
        if r.kind == "rule" and r.live
    ]


def _open_bugs(st) -> list[dict[str, Any]]:
    return [
        {
            "id": b.id,
            "item": b.item,
            "severity": b.severity,
            "fix_task": b.fix_task,
            "found_at": b.found_at,
            "globs": list(b.globs),
            "summary": b.title or b.summary,
        }
        for b in sorted(st.bugs.values(), key=lambda b: b.id)
        if not b.fixed_at and not b.invalid_at
    ]


def _chunked_bugs(bugs: list[dict[str, Any]], per: int) -> list[PP.Domain]:
    ids = [b["id"] for b in bugs]
    return [PP.Domain("", "bugs", [], c, chunk=len(ids) > per) for c in PP._chunks(ids, per)]


def _run_dir(repo: Path, cfg, run_id: str) -> Path:
    return Path(repo) / cfg.roadmap.reviews_dir / run_id


def _bundle(
    snap, st, cfg, run_id: str, template, phase: str = ""
) -> tuple[dict[str, str], list[PP.Domain], dict]:
    """``(files, domains, limits)``: every file of the run as text, by path relative to the run.
    ``phase`` scopes it to one phase's tasks: no decisions or bugs slices."""
    r = cfg.roadmap
    domains = PP.split_tasks(snap, by=r.domain_by, per_domain=r.domain_tasks, phase=phase)
    bugs = [] if phase else _open_bugs(st)
    bug_slices = _chunked_bugs(bugs, r.domain_tasks)
    decisions, rules = ([], []) if phase else (_decisions(st), _rules(st))
    extra: list[PP.Domain] = []
    if decisions or rules:
        extra.append(PP.Domain("", "decisions", [], [x["id"] for x in [*decisions, *rules]]))
    extra += bug_slices
    for n, d in enumerate(extra, len(domains) + 1):
        d.name = f"d{n:02d}"
    domains += extra
    files: dict[str, str] = {"index.json": PP.dumps(PP.index_doc(snap))}
    for d in domains:
        if d.kind == "tasks":
            files[f"domains/{d.name}.json"] = PP.dumps(
                PP.task_doc(snap, d, body_max=r.body_max_chars, run=run_id)
            )
    if decisions or rules:
        files["decisions.json"] = PP.dumps(
            PP.decisions_doc(decisions, rules, run=run_id, body_max=r.body_max_chars)
        )
    if bugs:
        files["bugs.json"] = PP.dumps(PP.bugs_doc(bugs, run=run_id, body_max=r.body_max_chars))
    for d in domains:
        vars_ = PP.brief_vars(d, run=run_id, max_findings=r.max_findings, body_max=r.body_max_chars)
        files[f"briefs/{d.name}.md"] = P.render(template, **vars_)
    limits = {
        "domain_tasks": r.domain_tasks,
        "body_max_chars": r.body_max_chars,
        "max_findings": r.max_findings,
    }
    return files, domains, limits


def _phase_problem(snap, phase: str) -> O.Outcome | None:
    """The refusal (or nothing) for a phase review of ``phase``, or None when it can be prepared."""
    if not phase:
        return None
    if snap.get(phase) is None or snap[phase]["kind"] != "phase" or snap[phase]["terminal"]:
        return O.refused(KIND, f"{phase!r} is not an open phase", action="prepare")
    if not PP.split_tasks(snap, by="phase", per_domain=1, phase=phase):
        return O.nothing(KIND, f"phase {phase} has no open task to review", action="prepare")
    return None


def prepare(repo: Path, args: dict[str, Any], agent: str = "") -> O.Outcome:
    _log, cfg, st = _load(repo, agent)
    snap = S.snapshot(st)
    if not S.scope(snap):
        return O.nothing(KIND, "no live work to review", action="prepare")
    phase = str(args.get("phase") or "")
    bad = _phase_problem(snap, phase)
    if bad is not None:  # an Outcome that is refused is falsy: compare to None
        return bad
    digest = S.graph_digest(snap)
    run_id = str(args.get("id") or "") or (
        f"rp-{CLOCK.now_utc():%Y%m%d%H%M%S}-{content_digest(f'{digest}{agent}{CLOCK.wall_ns()}', length=6)}"
    )
    if "/" in run_id or run_id.startswith("."):
        return O.failed(
            KIND, f"{run_id!r} is not a run id: a plain name, no path", action="prepare"
        )
    target = _run_dir(repo, cfg, run_id)
    if target.exists():
        return O.refused(
            KIND, f"run {run_id} already exists at {target}: name another", action="prepare"
        )
    try:
        template = P.resolve("roadmap_review", repo, P.overrides_from(cfg))
        files, domains, limits = _bundle(snap, st, cfg, run_id, template, phase)
    except P.TemplateError as exc:
        return O.failed(
            KIND, f"the reviewer instructions cannot be rendered: {exc}", action="prepare"
        )
    files["manifest.json"] = PP.dumps(
        PP.manifest_doc(
            run_id,
            by=cfg.roadmap.domain_by,
            digest=digest,
            domains=domains,
            limits=limits,
            phase=phase,
        )
    )
    try:
        fsio.ensure_ignored_dir(
            target, comment="a roadmap review run: machine-local, never committed"
        )
        for rel, text in sorted(files.items()):
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
            fsio.atomic_write(target / rel, text)
        (target / PP.FINDINGS_DIR).mkdir(exist_ok=True)
    except OSError as exc:
        return O.failed(
            KIND,
            f"cannot write the run directory {target}: {exc.strerror or exc}",
            action="prepare",
        )
    shown = [d.entry() for d in domains]
    return O.Outcome(
        kind=KIND,
        data={
            "action": "prepare",
            "run": run_id,
            "dir": str(target),
            "domains": shown,
            "files": len(files),
            "queue_digest": digest,
            "limits": limits,
        },
        exit=O.OK,
        reason=f"run {run_id}: {len(domains)} reviewer slice(s) in {target} "
        f"({len(files)} file(s)); reviewers write only {PP.FINDINGS_DIR}/<slice>.json",
    )
