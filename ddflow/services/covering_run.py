"""One recorded whole-suite run settles the merged items its tree holds (bug B9e3ecdb39e).

An agent cannot record a pass of a command gate (`handrecord`), so a whole-suite run of main
that was verified by hand could never settle the items it covers: only a re-run per item, one
whole suite each, could. This asks the LOG instead of the agent: another item's `unit_tests`
outcome is a covering run for a merged item when ddflow itself can see all of

* it is `passed`, was measured by `gate run` (it carries the digest of the command that ran, not
  a typed word), exited 0, took the WHOLE suite (`scope` full) and printed a pytest summary
  with passes and no failure;
* its command is this gate's command today (the digest matches);
* the tree it ran on was clean, and the item's merged commit is an ancestor of that tree's
  commit: the change is IN what was tested.

The caller turns it into the existing `covered` scope (`testscope.Scope`), recorded with the run it relied
on, so `gate run <merged item> unit_tests` settles the item without a suite and the evidence
names who ran what, on which tree. Nothing here records a pass on its own: no argument takes an
agent's word, and a run that cannot be verified covers nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..infra import worktree as W
from . import logblobs as LB
from .gates import evidence as EV

GATE = "unit_tests"
#: a pytest summary line that reports failures or errors is no whole-suite pass
_BAD = re.compile(r"\b(?:failed|errors?)\b", re.I)
_PASSED = re.compile(r"\bpassed\b", re.I)


@dataclass(frozen=True)
class CoveringRun:
    """The verified run that settles an item: whose, on what tree, at what content."""

    item: str
    tree_sha: str
    merged_sha: str
    at: str
    output_digest: str

    def covered_by(self) -> str:
        return f"{GATE} full run {self.tree_sha[:12]} of {self.item}"

    def why(self) -> str:
        return (
            f"a whole-suite run of {self.item} on {self.tree_sha[:12]} holds this item's merged "
            f"commit {self.merged_sha[:12]} and passed"
        )

    def evidence(self) -> dict[str, Any]:
        return {
            "covering_item": self.item,
            "covering_tree_sha": self.tree_sha,
            "covering_at": self.at,
            "covering_output_digest": self.output_digest,
            "merged_sha": self.merged_sha,
        }


def _whole_suite_pass(rec: Any, command_digest: str) -> dict[str, Any] | None:
    """The run's evidence when ``rec`` is a measured, passing, whole-suite run of this gate's
    command on a clean tree, else None."""
    if rec is None or getattr(rec, "outcome", "") != "passed":
        return None
    ev = LB.full(rec.evidence or {})
    if not isinstance(ev, dict) or ev.get("scope") != "full" or str(ev.get("exit")) != "0":
        return None
    if not command_digest or ev.get("command_digest") != command_digest:
        return None  # typed by hand (no run measures the digest), or another command
    summary = " ".join(str(s) for s in ev.get("summary") or ())
    if not _PASSED.search(summary) or _BAD.search(summary):
        return None
    if not str(ev.get("tree_sha", "")).endswith("+clean"):
        return None
    return ev


def _holds(tree: Path, head: str, merged_sha: str) -> bool:
    """Whether ``head`` names a commit that has ``merged_sha`` as an ancestor."""
    found = W.git(tree, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}") if head else None
    if found is None or not found.ok or not found.out:
        return False
    return W.git(tree, "merge-base", "--is-ancestor", merged_sha, found.out).ok


def covering_run(cfg: Any, st: Any, it: Any, command: str, tree: Path) -> CoveringRun | None:
    """The newest verified whole-suite run whose tree holds ``it``'s merged commit, looking at
    no more than `[ci].covering_run_max` candidates (newest first); None when there is none."""
    merged = str(getattr(it, "merged_sha", "") or "")
    if not merged or it.kind == "phase" or not W.rev(tree, merged):
        return None
    limit = int(cfg.ci.covering_run_max)
    if limit <= 0:
        return None
    want = EV.digest(command)
    runs = []
    for other in st.items.values():
        rec = other.gates.get(GATE)
        if other.id != it.id and (ev := _whole_suite_pass(rec, want)) is not None:
            runs.append((rec.at, other.id, ev))
    runs.sort(key=lambda r: (r[0], r[1]), reverse=True)
    for at, item, ev in runs[:limit]:
        tree_sha = str(ev["tree_sha"])
        if _holds(tree, EV.head_of(tree_sha), merged):
            return CoveringRun(item, tree_sha, merged, at, str(ev.get("output_digest", "")))
    return None
