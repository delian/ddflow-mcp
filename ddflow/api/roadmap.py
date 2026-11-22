"""`ddflow roadmap review`: the periodic review of the work queue (RR-lint, RR-check, RR-apply).

One entry, `review`, with an operation (`action`). `lint` and `check` are READ-ONLY; `run`, `apply`,
`rollback` and `list` are in `api.roadmap_apply`:

* `lint`  folds the queue, runs the findings engine (`services.roadmap_review.lint`) and returns the
          classified report;
* `check` validates a findings document (a file, `id`; by default the lint's own findings) with
          `services.roadmap_review.check`: exit 0 only when every finding is clean.

Neither of those writes. The MECHANICAL classes are applied by `run` under a snapshot, and every
other finding is a proposal for the operator (decision D-roadmap-review-modes).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..services.roadmap_review import check as K
from ..services.roadmap_review import lint as L
from ..services.roadmap_review import snapshot as S
from . import roadmap_apply as RA
from . import roadmap_full as RF
from . import roadmap_prepare as RP
from ._base import _load

KIND = "roadmap.review"
#: The operations, in help order. Extended by the RR tasks that add them.
READ_OPS = ("lint", "check", "list")
ACT_OPS = ("run", "plan", "apply", "rollback")
AGENT_OPS = ("prepare", "full", "collect", "stop")
OPS = (*READ_OPS[:2], *ACT_OPS, READ_OPS[2], *AGENT_OPS)


def review(repo: Path, args: dict[str, Any], agent: str = "") -> O.Outcome:
    """Run one roadmap review operation (``args["action"]``, default `lint`)."""
    op = args.get("action") or "lint"
    if op not in OPS:
        return O.refused(KIND, f"unknown roadmap review operation {op!r}: one of {', '.join(OPS)}")
    raw = args.get("limit")
    limit = raw
    if raw is not None:
        whole = isinstance(raw, int) and not isinstance(raw, bool)
        if isinstance(raw, str) and re.fullmatch(r"-?[0-9]{1,9}", raw.strip()):
            limit, whole = int(raw), True
        if not whole:
            return O.refused(KIND, f"limit must be a whole number of rows, got {raw!r}")
    if limit is not None and limit < 0:
        return O.refused(KIND, f"limit must be 0 (all rows) or more, got {limit}")
    if op == "plan":  # what `run` would do, changing nothing: the dry run an agent can ask for
        op, args = "run", {**args, "dry_run": True}
    if op == "prepare":
        return RP.prepare(repo, args, agent)
    if op in ("full", "collect", "stop"):
        return {"full": RF.full, "collect": RF.collect, "stop": RF.stop}[op](repo, args, agent)
    if op in ("run", "apply", "rollback", "list"):
        return {
            "run": RA.run,
            "apply": RA.apply_proposal,
            "rollback": RA.rollback,
            "list": RA.list_runs,
        }[op](repo, args, agent)
    _log, cfg, st = _load(repo, agent)
    if op == "check":
        return _check(repo, cfg, st, args.get("id") or "")
    report = L.lint_state(st, cfg)
    if not report.items:
        return O.nothing(KIND, "no live work to review", **report.as_dict())
    by = report.by_class
    reason = (
        f"{report.items} open item(s): {by['mechanical']} mechanical finding(s) "
        f"(applied by a later operation, never by lint), {by['proposal']} proposal(s), "
        f"{by['skipped']} skipped"
    )
    data = {**report.as_dict(), "action": op, "limit": limit}
    return O.Outcome(kind=KIND, data=data, exit=O.OK, reason=reason)


def _read(repo: Path, name: str, cap: int) -> list[Any] | str:
    """The findings of the document at ``name`` (relative to the working directory, else the
    repository), or why it cannot be read."""
    path = Path(name)
    if not path.is_absolute() and not (Path.cwd() / path).exists():
        path = repo / path
    try:
        if not path.is_file():
            return f"{name} is not a regular file"
        with path.open("rb") as fh:
            data = fh.read(
                cap + 1 if cap else -1
            )  # never more than the cap, whatever the size says
        if cap and len(data) > cap:
            return f"{name} is larger than [roadmap].check_max_bytes ({cap} bytes)"
        return K.findings_of(json.loads(data.decode("utf-8")))
    except OSError as exc:
        return f"cannot read {name}: {exc.strerror or exc}"
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        return f"{name} is not a findings document (json): {type(exc).__name__}: {str(exc)[:120]}"


def _check(repo: Path, cfg, st, name: str) -> O.Outcome:
    snap = S.snapshot(st)
    if name:
        found = _read(repo, name, cfg.roadmap.check_max_bytes)
        if isinstance(found, str):
            return O.failed(KIND, found, action="check", clean=False)
        findings = found
    else:
        findings = [f.as_dict() for f in L.lint_state(st, cfg).findings]
    rep = RA.check_findings(cfg, st, snap, findings)
    data = {**rep.as_dict(), "action": "check"}
    n = len(rep.problems)
    if rep.clean:
        return O.Outcome(
            kind=KIND,
            data=data,
            exit=O.OK,
            reason=f"{rep.checked} finding(s) checked: clean ({len(rep.accepted)} accepted, "
            f"{len(rep.dropped)} already known)",
        )
    return O.Outcome(
        kind=KIND,
        data=data,
        exit=O.FAIL,
        reason=f"{rep.checked} finding(s) checked: {n} problem(s), {len(rep.accepted)} accepted",
    )
