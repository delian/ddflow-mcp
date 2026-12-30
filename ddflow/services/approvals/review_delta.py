"""The standing rule `review_delta_triaged` (RA-policy-review-delta): ONE more review round for a gate
whose rounds are used up, when all that is owed is a look at what changed since its last review.

It ships off, answers only inside a window the operator opened (`policy._rule_stamp`) and grants a
review, never a pass: the round's own verdict is the gate's. Every condition is read from ddflow's
records, git and the round it is about to run. The agent's reason and the text of a triage probe are
never read: a probe that says `fixed in <sha>` proves nothing here, the commit does."""

from __future__ import annotations

import re
from typing import Any

from ...adapters import git as GIT
from ...config import Config
from ...core.handlers.asks import asks_of
from .. import logblobs as LB
from ..away import window as AW
from ..gates.failed_review import _cleared_after_delta, _digests_of
from ..gates.review_debt import _round_findings
from ..gates.reviewed_paths import REVIEWED_PATHS_FIELD
from ..gates.rounds import rounds_used
from ..gates.unanswered import why_unanswered
from . import policy as PO
from .canon import Canon

KNOB = "[approvals].policy_review_delta_rounds"
#: The file a finding cites, as `path:line`. One that names no line names no place to look at.
_CITED = re.compile(r"([\w./+@-]+):\d+")
_VERDICTS = ("refuted", "confirmed")


def budget_spent(it, gate: str, cfg: Config) -> bool:
    """The rule's cheap precondition: ``gate`` has a limit of rounds and has used it up."""
    cap = cfg.review.max_rounds
    return cap > 0 and rounds_used(it, gate) >= cap


def granted(state, subject: str) -> int:
    """How many rounds the rule ever granted ``subject`` (item and gate). Grants are counted, not
    spent uses: a use given back, by hand or because no reviewer replied, does not reset the cap."""
    return sum(
        1
        for r in asks_of(state).values()
        if r["policy"]
        and r["answered_by"] == f"policy:{PO.REVIEW_DELTA_RULE_ID}"
        and r["subject"] == subject
    )


def _confirmed(it, gate: str) -> dict[str, dict] | str:
    """The confirmed findings of every round of ``gate`` by digest, or why the findings do not all
    have a verdict. A finding a later round dropped still needs one."""
    mine = it.triage.get(gate, {})
    out: dict[str, dict] = {}
    for run in it.runs_of(gate):
        found = _round_findings(run)
        if found is None:
            return f"the findings of an earlier {gate} round cannot be read back"
        for f in found:
            verdict = mine.get(f["digest"], {}).get("verdict")
            if verdict not in _VERDICTS:
                return f"finding {_name(f)} has no verdict"
            if verdict == "confirmed":
                out[f["digest"]] = f
    return out


def _name(f: dict) -> str:
    return repr(str(f.get("title") or f.get("location") or f["digest"]))


def record_problem(state, it, canon: Canon, cfg: Config, reason: str) -> str:
    """Why the record of the gate does not let the rule answer ("" when it does). ``reason``, the
    agent's words, is not read."""
    gate = canon.target
    if not budget_spent(it, gate, cfg):
        return f"the review rounds of {gate} are not used up"
    most, given = cfg.approvals.policy_review_delta_rounds, granted(state, canon.subject())
    if given >= most:
        return f"the rule granted {given} round(s) to {it.id}.{gate} already, {KNOB} is {most}"
    if why_unanswered(it, gate):
        return f"a failure of {gate} recorded by hand is unanswered, and a delta does not answer it"
    found = _confirmed(it, gate)
    return found if isinstance(found, str) else ""


def _raised(run) -> set[str]:
    """The digests ``run`` raised itself (a delta's record also carries the earlier rounds')."""
    ev = run.evidence or {}
    own = ev.get("delta_raised")
    if ev.get("review_kind") == "delta" and isinstance(own, list):
        return {str(d) for d in own}
    return _digests_of(ev)


def _own_files(cfg: Config, since: str, tip: str) -> set[str]:
    """The files the item's OWN commits after ``since`` changed: not what a merge brought in, not an
    uncommitted edit. Nothing when git cannot say."""
    if cfg.root is None or not since or GIT.is_ancestor(cfg.root, since, tip) is not True:
        return set()
    args = ("log", "--first-parent", "--no-merges", "--no-renames", "--name-only", "--format=")
    return {p.strip("\n") for p in GIT.paths(cfg.root, *args, f"{since}..{tip}") or []}


def _content_moved(cfg: Config, evidence: dict, path: str, tip: str) -> bool:
    """Is ``path`` as committed at ``tip`` other than the round of ``evidence`` saw it? A review also
    covers uncommitted edits, so committing those very edits afterwards is no fix, and neither is a
    change taken back. False when the round recorded no content of the file."""
    seen = LB.value(evidence, REVIEWED_PATHS_FIELD)
    if not isinstance(seen, dict) or path not in seen or cfg.root is None:
        return False
    listed = GIT.run(cfg.root, "--literal-pathspecs", "ls-tree", "--full-tree", tip, "--", path)
    if not listed.ok:
        return False
    # `<mode> blob <oid>\t<path>`, nothing for a file the commit does not have
    fields = listed.out.split("\t", 1)[0].split()
    return seen[path] != (f"{fields[0]} {fields[2]}" if fields else "")


def _fixed(it, gate: str, finding: dict, cfg: Config, tip: str) -> bool:
    """Did a delta round already clear the confirmed ``finding``, or did a commit of the item after the
    last round that raised it change the very file it cites, so that it differs from what that round
    saw? Whether that commit is right is what the granted round is for."""
    runs = it.runs_of(gate)
    if _cleared_after_delta(runs, finding["digest"]):
        return True
    raised = [r for r in runs if finding["digest"] in _raised(r)]
    cited = _CITED.search(str(finding.get("location") or ""))
    if not raised or not cited:
        return False
    ev, path = raised[-1].evidence or {}, cited.group(1)
    since = str(ev.get("reviewed_head") or "")
    return path in _own_files(cfg, since, tip) and _content_moved(cfg, ev, path, tip)


def round_problem(it, canon: Canon, cfg: Config, reason: str, facts: dict[str, Any] | None) -> str:
    """Why the round itself does not let the rule answer ("" when it does). ``facts`` is what the
    review computed of the round it is about to run (`api.review.scope`): ``delta`` (a delta from the
    gate's last review, its start and tip not chosen by the caller), ``since`` (that review's head),
    ``tip`` and ``tiers`` (how far every reviewer that may answer is from the author)."""
    gate = canon.target
    if facts is None:
        return "nothing is known about the round"
    if not facts["delta"]:
        return "the round is not a delta from the gate's last review (run it with --delta alone)"
    last = next(
        (r.evidence for r in reversed(it.runs_of(gate)) if r.evidence.get("reviewed_head")), None
    )
    if last is None or not facts["since"] or facts["since"] != last["reviewed_head"]:
        return "there is no earlier review of the gate to take a delta from"
    if last.get("status") != "REVIEWED":
        return "the gate's last review did not cover its whole diff"
    if cfg.root is None or GIT.is_ancestor(cfg.root, facts["since"], facts["tip"]) is not True:
        return "the branch no longer holds the head the gate's last review covered"
    # `gates.review_tier`: "family" is the tier of a reviewer OUTSIDE the author's family
    near = sorted(name for name, tier in facts["tiers"].items() if tier != "family")
    if near or not facts["tiers"]:
        return (
            f"not every reviewer is known to be of another family than the author: {near or 'none'}"
        )
    found = _confirmed(it, gate)
    if isinstance(found, str):
        return found
    for f in found.values():
        if not _fixed(it, gate, f, cfg, facts["tip"]):
            return f"no later commit of the item changed the file of confirmed finding {_name(f)}"
    return ""


def note(canon: Canon, cfg: Config, facts: dict[str, Any] | None, approval: str) -> str:
    """Why the rule did not answer a refused round, for the agent; "" when it is not switched on.
    With an ``approval`` the call said `--approval request`, which always asks a person, no rule."""
    rule = PO.REVIEW_DELTA_RULE_ID
    if not AW.switched_on(facts["state"] if facts else None, cfg, rule):
        return ""
    if approval:
        return (
            f" `--approval request` always asks a person: the standing rule {rule} is consulted "
            "only when the same `--delta --force` command runs without `--approval`."
        )
    if facts is None:  # several gates in one call: that review is a full one
        return f" The standing rule {rule} answers one gate at a time: name one `--gate`."
    state = facts["state"]
    it = state.items[canon.item]
    why = record_problem(state, it, canon, cfg, "") or round_problem(it, canon, cfg, "", facts)
    why = why or "no window that allows it is open, or its limit of uses is reached"
    return f" The standing rule {rule} did not answer: {why}."
