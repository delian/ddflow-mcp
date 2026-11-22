"""The agent half of a roadmap review pass: dispatch plan and findings intake (RR-run,
D-roadmap-review-modes).

PURE: manifests and texts go in, plans and parsed findings come out; the api layer reads and writes.

* ``launch_command`` turns the operator's launcher template into one reviewer's command. The
  template is `[roadmap].reviewer_launch`; its placeholders are CLOSED (`PLACEHOLDERS`), each value
  is shell-quoted, and an unknown placeholder is refused, so a template cannot reach for anything the
  run did not hand it.
* ``dispatch_plan`` decides, per slice, whether it is launched now or left for the lead: the pass
  budget (`max_reviewers`) and the kill switch (a `STOP` file in the run directory) are inputs.
* ``parse_findings`` reads one reviewer's findings file, cut at ``max_findings``: a reviewer that
  filed more than it was told has the rest dropped, counted and named.

Reviewers never apply anything: what they file goes through `check` and becomes PROPOSALS
(`api.roadmap_apply`), and the pass is recorded by `cadence.ran roadmap_full_review`.
"""

from __future__ import annotations

import json
import shlex
import string
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import check as K

#: What a launcher template may name, and what each is.
PLACEHOLDERS = {
    "brief": "absolute path of the slice's reviewer instructions",
    "findings": "absolute path of the ONE file the reviewer writes",
    "slice": "the slice name (d01 ...)",
    "run": "the run id",
    "dir": "absolute path of the run directory",
    "stop": "absolute path of the STOP file: a launcher may stop early when it exists",
}
STOP = "STOP"
DISPATCH = "dispatch.json"
LOGS = "logs"


class TemplateProblem(ValueError):
    """The launcher template cannot be used."""


def check_template(template: str) -> None:
    """Raise `TemplateProblem` unless every placeholder of ``template`` is one of `PLACEHOLDERS`
    (positional or attribute/index forms, which can read more than a value, are refused)."""
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise TemplateProblem(f"not a valid template: {exc}") from exc
    for _lit, name, spec, conv in parsed:
        if name is None:
            continue
        if name not in PLACEHOLDERS or spec or conv:
            raise TemplateProblem(
                f"placeholder {{{name}}} is not one of {', '.join(sorted(PLACEHOLDERS))}"
            )


def launch_command(template: str, values: Mapping[str, str], *, timeout_s: int = 0) -> str:
    """The shell command that starts one reviewer: ``template`` with each placeholder replaced by
    its shell-quoted value, under ``timeout`` when ``timeout_s`` is set."""
    check_template(template)
    cmd = template.format(**{k: shlex.quote(str(v)) for k, v in values.items()})
    return f"timeout {int(timeout_s)} sh -c {shlex.quote(cmd)}" if timeout_s > 0 else cmd


@dataclass(frozen=True)
class Step:
    slice: str
    kind: str
    brief: str
    findings: str
    #: ``launch`` now, or leave it (``not_launched``) for the lead, with the reason.
    launch: bool
    why: str = ""


def dispatch_plan(
    manifest: Mapping[str, Any], *, can_launch: bool, max_reviewers: int, stopped: bool
) -> list[Step]:
    """One step per slice of the run. The first ``max_reviewers`` slices launch (0 launches none)
    when a launcher is configured and the run is not stopped; the others say why not."""
    steps: list[Step] = []
    launched = 0
    for d in manifest["domains"]:
        why = ""
        if stopped:
            why = "the run is stopped (STOP file)"
        elif not can_launch:
            why = "no launcher configured: the lead starts a reviewer with this brief"
        elif launched >= max_reviewers:
            why = f"over the pass budget of {max_reviewers} reviewer(s): next pass or by hand"
        steps.append(Step(d["domain"], d["kind"], d["brief"], d["findings"], not why, why))
        launched += not why
    return steps


def parse_findings(raw: str, *, max_findings: int) -> tuple[list[Any], int] | str:
    """``(findings kept, how many were dropped over the cap)`` from a findings file's text, or why
    it cannot be read. 0 as ``max_findings`` means no cap."""
    try:
        found = K.findings_of(json.loads(raw))
    except (ValueError, RecursionError) as exc:
        return f"not a findings document: {type(exc).__name__}: {str(exc)[:100]}"
    if max_findings and len(found) > max_findings:
        return found[:max_findings], len(found) - max_findings
    return found, 0


def slice_of(index: int, sizes: Sequence[tuple[str, int]]) -> str:
    """The slice a combined finding index belongs to (``sizes``: slice name and finding count, in
    the order they were concatenated)."""
    for name, n in sizes:
        if index < n:
            return name
        index -= n
    return ""
