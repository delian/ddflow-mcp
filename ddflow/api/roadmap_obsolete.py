"""The production half of the obsolete-bug pass (B1f7c53e77e, D-roadmap-review-modes).

`services.roadmap_review.obsolete` JUDGES; this module reads the queue and runs the tests:

* ``findings`` picks the open bugs tagged ``baseline-red``, takes each one's failing test ids
  and base from the fields the filer recorded on `bug.found` (B1e7a0c907f), or, for a bug
  filed before those fields existed, reads them back from its summary
  (`services.baseline_summary`), and
  hands them with a recheck runner to the detector. Every candidate becomes a PROPOSAL filed
  on the bug's live fix task (the roadmap review's queue holds work items, not bugs). Bounded:
  at most `[roadmap].max_proposals` fix tasks and `[roadmap].max_bugs_per_run` bugs per pass
  (all bugs sharing a fix task are rechecked together, never split; an oversized task runs
  alone); the rest are named in a note.
* ``runner`` rechecks one bug's ids TOGETHER, in ONE pytest run per bug (tests that fail only
  in combination still fail; the cost is one run per bug, bounded by the fix-task cap), in ONE
  scratch checkout of the base tip made for the pass, with the project's own unit_tests command
  plus ``-rA``. Each id gets its OWN verdict from pytest's short test summary: ``passed`` only
  when a PASSED line names it and no other status does; ``failed`` when a FAILED line names
  it. A skipped, errored or never-collected id (an empty file, a test the base no longer has),
  a command that is not pytest, no unit_tests gate, no base or no scratch tree is
  ``unavailable`` with the reason -- never a pass.

Nothing here closes a bug or abandons a task: the operator decides each proposal.

Ports and adapters: no new port. The scratch checkout is the existing git-worktree port in
`ddflow/infra/worktree` (`scratch_tree`, `rev`, `default_branch`); the test command runs through
the existing gate runner `services.gates.run_command_gate` (the same pair `api.gate_baseline`
uses to measure a base); the open bugs are read from the folded `State` handed in. This module
is api-layer orchestration; the judging is the pure service `roadmap_review.obsolete`. Both
side effects are injectable for tests and fakes: ``runner(..., gates=, run=)`` and
``findings(..., make_runner=)``.
"""

from __future__ import annotations

import contextlib
import shlex
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any

from ..core import defs as D
from ..infra import worktree as W
from ..services import baseline_summary as BSUM
from ..services import gates as G
from ..services import testselect as TS
from ..services.gates.defs import load_gates
from ..services.gates.testcmd import counts_of
from ..services.roadmap_review import classes as C
from ..services.roadmap_review import obsolete as OBS
from ..services.roadmap_review import proposals as PR
from ..services.roadmap_review import runs as RN

TAG = OBS.TAG
#: How many deferred bug ids a note names before it only counts the rest.
SHOWN = 20
#: The id the recheck runs under: NOT a cached gate (`resultcache.GATES`), so neither the result
#: cache nor a shared in-flight run can hand back an outcome without the output it is read from.
RUN_ID = "obsolete_recheck"
#: The header pytest prints before the short test summary that `-rA` fills.
_HEADER = "short test summary info"
#: pytest's short-test-summary statuses (`-rA`); a line is ``<STATUS> <node id>[ - reason]``.
_STATUSES = ("PASSED", "FAILED", "ERROR", "XFAIL", "XPASS", "SKIPPED")
#: The statuses that are no pass and no failure: one anywhere leaves the run incomplete.
_NO_VERDICT = ("ERROR", "XFAIL", "XPASS", "SKIPPED")
Recheck = Callable[[str, str], OBS.Recheck]


def candidates(st, snap: Mapping[str, Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """``(rows for the detector, notes)``: every open baseline-red bug with readable test ids
    and a live fix task; each one left out for another reason is a note, never silence."""
    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    for bug in sorted(st.bugs.values(), key=lambda b: b.id):
        if bug.fixed_at or bug.invalid_at or TAG not in bug.tags:
            continue
        # The recorded field first (B1e7a0c907f); the summary parser only for an older bug.
        ids = list(bug.test_ids) or BSUM.ids_of_summary(bug.summary)
        if not ids:
            notes.append(f"{bug.id}: cannot read a failing test id from its summary")
            continue
        task = snap.get(bug.fix_task) if bug.fix_task else None
        if task is None or task.get("terminal"):
            notes.append(f"{bug.id}: no live fix task to attach an obsolete proposal to")
            continue
        rows.append(
            {
                "id": bug.id,
                "state": "open",
                "tags": list(bug.tags),
                "regression_tests": ids,
                "target": bug.fix_task,
                "base": bug.test_base or BSUM.base_of_summary(bug.summary),
            }
        )
    return rows, notes


def _decided(st, key: str) -> bool:
    """Is the proposal for ``key`` open or decided (accepted, rejected)? Then the run would not
    file it again (`roadmap_apply._partition`): only a missing or expired one may be."""
    held = st.defs.get(D.key(PR.KIND, f"RRP-{key}"))
    return held is not None and held.live and held.fields.get("state", "open") != "expired"


def _open(st, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """``(rows still to recheck, notes)``: a bug whose obsolete proposal is open or already
    decided is not run again (the run would not re-file it); a decided one is named each pass
    with how to re-arm it, so it is never silently parked."""
    todo: list[dict[str, Any]] = []
    notes: list[str] = []
    for r in rows:
        key = C.key_of(OBS.KIND, [r["target"]], None)
        if not _decided(st, key):
            todo.append(r)
            continue
        state = st.defs[D.key(PR.KIND, f"RRP-{key}")].fields.get("state", "open") or "open"
        if state != "open":
            notes.append(
                f"{r['id']}: not rechecked: its obsolete proposal RRP-{key} was {state}; "  # nosec B608 -- CLI advice text, not SQL
                f"expire it (`ddflow update RRP-{key} --set state=expired`) to recheck"
            )
    return todo, notes


def _merge_shared(found: list[C.Finding]) -> list[C.Finding]:
    """One proposal per fix task: bugs that share a fix task are named together, so neither
    is dropped as a duplicate of the other (same kind, ids and op give the same key)."""
    by: dict[tuple[str, ...], list[C.Finding]] = {}
    for f in found:
        by.setdefault(f.ids, []).append(f)
    out: list[C.Finding] = []
    for ids, group in by.items():
        if len(group) == 1:
            out.append(group[0])
            continue
        out.append(
            C.Finding(
                group[0].kind,
                group[0].cls,
                ids,
                "; ".join(f.detail for f in group),
                "; ".join(f.evidence for f in group),
            )
        )
    return out


def findings(repo: Path, cfg, st, snap, *, make_runner=None) -> OBS.Report:
    """The obsolete-bug proposals of one roadmap review pass, with every note."""
    everyone, notes = candidates(st, snap)
    rows, parked = _open(st, everyone)
    notes += parked
    cap = max(0, int(cfg.roadmap.max_proposals))
    max_bugs = max(0, int(cfg.roadmap.max_bugs_per_run))
    rows, rest, alone = _capped(rows, cap, max_bugs, start_after=resume_point(st))
    notes += alone
    if rest:
        shown = ", ".join(rest[:SHOWN]) + (f" (+{len(rest) - SHOWN})" if len(rest) > SHOWN else "")
        notes.append(
            f"obsolete_baseline_red: {len(rest)} more baseline-red bug(s) not rechecked "
            f"this pass ([roadmap].max_proposals = {cap} fix tasks, max_bugs_per_run = "
            f"{max_bugs}): {shown}"
        )
    if not rows:
        return OBS.Report(notes=notes)
    report = _judged(repo, cfg, rows, make_runner or runner, siblings=open_bugs_by_task(st))
    report.notes[:0] = notes
    report.resume = rows[-1]["target"]
    return report


def resume_point(st) -> str:
    """The fix task the last roadmap review pass rechecked last ("" before any): the next pass
    starts after it, so a group that stays red at the head cannot starve the ones behind it."""
    passes = [r for r in RN.runs(st) if r["subject"] == RN.PASS]
    return str(passes[-1]["evidence"].get("obsolete_resume") or "") if passes else ""


def _capped(
    rows: list[dict[str, Any]], cap: int, max_bugs: int, start_after: str = ""
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """``(rows to recheck, ids left for a later run, notes)``: whole fix tasks in order, at
    most ``cap`` of them (one proposal each) and -- ``max_bugs`` > 0 -- no more bugs than
    ``max_bugs``, starting after ``start_after`` (the last pass's `resume_point`) and wrapping; the
    kept groups are a PREFIX of that order, so the next pass resumes at the first one left. Bugs
    sharing a task are never split (a split group could never be proposed:
    its other bug is always "not rechecked"); the first whole task is always taken, so one
    larger than ``max_bugs`` runs alone and a note says so."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(r["target"], []).append(r)
    order = list(groups)
    if start_after in groups:  # rotate: the groups after the last one rechecked go first
        at = order.index(start_after) + 1
        groups = {t: groups[t] for t in order[at:] + order[:at]}
    kept: list[dict[str, Any]] = []
    rest: list[str] = []
    notes: list[str] = []
    taken = 0
    full = False  # once one group waits, every later one waits too: the kept set is a prefix
    for target, group in groups.items():
        fits = not max_bugs or len(kept) + len(group) <= max_bugs
        full = full or taken >= cap or not (fits or not kept)
        if not full:
            kept += group
            taken += 1
            if not fits:
                notes.append(
                    f"obsolete_baseline_red: fix task {target} has {len(group)} bugs, more than "
                    f"[roadmap].max_bugs_per_run = {max_bugs}: it runs alone this pass"
                )
            continue
        rest += [r["id"] for r in group]
    return kept, rest, notes


def open_bugs_by_task(st) -> list[dict[str, str]]:
    """Every open bug that names a fix task, whatever its tags or summary: each one holds that
    task back from an obsolete proposal until it too is shown obsolete."""
    return [
        {"id": b.id, "target": b.fix_task}
        for b in sorted(st.bugs.values(), key=lambda b: b.id)
        if b.fix_task and not (b.fixed_at or b.invalid_at)
    ]


def _judged(repo: Path, cfg, rows: list[dict[str, Any]], make_runner, siblings=None) -> OBS.Report:
    """The detector over ``rows``, with one proposal per fix task -- and none for a fix task
    another of its open bugs still needs (``siblings``: every open bug naming a fix task):
    that bug still fails or could not be judged, or was not rechecked this pass."""
    wanted = {r["id"]: list(r["regression_tests"]) for r in rows}
    bases = {r["id"]: r.get("base") or "" for r in rows}
    with make_runner(repo, cfg, wanted, bases=bases) as recheck:
        report = OBS.baseline_red(rows, recheck)
    proposed = {OBS.bug_of(f) for f in report.findings}
    ran = set(wanted)
    held: dict[str, dict[str, list[str]]] = {}
    for r in siblings if siblings is not None else rows:
        if r["id"] not in proposed:
            why = "did not pass on the base" if r["id"] in ran else "not rechecked this pass"
            held.setdefault(r["target"], {}).setdefault(why, []).append(r["id"])
    kept = []
    for f in report.findings:
        if f.ids[0] in held:
            reasons = "; ".join(f"{', '.join(ids)} {why}" for why, ids in held[f.ids[0]].items())
            report.notes.append(f"{f.ids[0]}: not proposed: its other bug(s) {reasons}")
            continue
        kept.append(f)
    report.findings = _merge_shared(kept)
    return report


def _unavailable(why: str) -> OBS.Recheck:
    return OBS.Recheck("unavailable", detail=why)


def _is_header(line: str) -> bool:
    """pytest's banner: ``==== short test summary info ====`` (a result line merely naming
    the words in its reason is not one)."""
    bare = line.strip()
    return bare.startswith("=") and bare.endswith("=") and bare.strip("= ") == _HEADER


def _summary_section(text: str) -> list[str]:
    """The lines after pytest's LAST ``short test summary info`` header; [] without one, so a
    status-shaped line a test printed (``-s``) is never read as a result."""
    lines = text.splitlines()
    heads = [n for n, line in enumerate(lines) if _is_header(line)]
    return lines[heads[-1] + 1 :] if heads else []


def _statuses(text: str, test_id: str) -> set[str]:
    """The short-summary statuses of every node that belongs to ``test_id`` (itself, one of
    its parameters, or a test in a named file)."""
    found: set[str] = set()
    for line in _summary_section(text):
        status, _sep, rest = line.strip().partition(" ")
        if status not in _STATUSES or not rest.startswith(test_id):
            continue
        after = rest[len(test_id) : len(test_id) + 1]
        if after in ("", " ", "[", ":"):
            found.add(status)
    return found


def _incomplete(section: list[str]) -> str:
    """Why the run left some test of the named ids without a verdict, or "". A SKIPPED line
    names the frame that called skip, not the node, and a deselection names nothing, so
    neither can be pinned to one id: either makes every not-failed id of the run unjudged
    (the detector needs them ALL to pass, so nothing true is lost)."""
    seen = Counter(line.strip().partition(" ")[0] for line in section)
    parts = [f"{seen[s]} {s}" for s in _NO_VERDICT if seen[s]]
    cut = counts_of(" ".join(section)).get("deselected", 0)
    parts += [f"{cut} deselected"] * bool(cut)
    return ", ".join(parts)


def _verdicts(ids: list[str], sha: str, outcome: str, text: str) -> dict[str, OBS.Recheck]:
    """Each id's own verdict from ONE run of them all: failed when a FAILED line names it;
    passed only when PASSED alone names it and the run left nothing unjudged (`_incomplete`);
    no short summary (it could not run, or crashed) leaves every id without a verdict."""
    where = f"the run on {sha[:8]}"
    if outcome not in ("passed", "failed"):
        return {i: _unavailable(f"{where} ended {outcome or 'without a verdict'}") for i in ids}
    gap = _incomplete(_summary_section(text))
    out: dict[str, OBS.Recheck] = {}
    for i in ids:
        seen = _statuses(text, i)
        if "FAILED" in seen:
            out[i] = OBS.Recheck("failed", commit=sha)
        elif gap:
            out[i] = _unavailable(f"{where} left tests unjudged ({gap}): no verdict")
        elif seen == {"PASSED"}:
            out[i] = OBS.Recheck("passed", commit=sha)
        else:
            why = ", ".join(sorted(seen - {"PASSED"})) or "no result line (not collected?)"
            out[i] = _unavailable(f"{where} gave it no pass: {why}")
    return out


def _runs_pytest(command: str) -> bool:
    """Does the CONFIGURED command run pytest itself? (`testselect.run_command` would otherwise
    synthesize ``pytest -q`` for a pytest project whose command is ``make test``: a different
    runner, environment and options than the project's own.)"""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return any(PurePosixPath(t).name in ("pytest", "py.test") for t in tokens)


def _default_run(cfg):
    """`run_command_gate` with the WHOLE output kept, for the short test summary."""

    def run(g, where):
        kept: list[str] = []

        def keep(text: str) -> str:
            kept.append(text)
            return ""

        outcome, ev = G.run_command_gate(g, where, cfg=cfg, keep_output=keep)
        return outcome, {**ev, "output_text": "".join(kept)}

    return run


@contextlib.contextmanager
def runner(
    repo: Path, cfg, wanted: Mapping[str, list[str]], *, bases=None, gates=None, run=None
) -> Iterator[Recheck]:
    """A ``recheck(bug_id, test_id)``: each bug's named ids run ONCE, together, on the tip of
    the base it was filed against (``bases``; the default branch when none was recorded), in
    one scratch checkout per base made for the pass; each id reads its own verdict. ``wanted``
    names the bugs and ids the pass may ask about; anything else is not run."""
    gdef = (load_gates(repo, cfg) if gates is None else gates).get("unit_tests")
    default = W.default_branch(repo)
    execute = run or _default_run(cfg)
    done: dict[str, dict[str, OBS.Recheck]] = {}
    with contextlib.ExitStack() as stack:
        trees: dict[str, Path | None] = {}

        def checkout(sha: str) -> Path | None:
            if sha not in trees:
                made = stack.enter_context(
                    W.scratch_tree(repo, sha, detach=True, prefix="ddflow-obsolete.", quiet=True)
                )
                trees[sha] = made.path
            return trees[sha]

        def measure(ids: list[str], base: str) -> dict[str, OBS.Recheck]:
            sha = W.rev(repo, base) if base else ""
            why = ""
            if gdef is None or not gdef.is_command_gate:
                why = "no unit_tests command to run the test with"
            elif not sha:
                why = f"the base {base or '(none)'} does not resolve"
            elif (where := checkout(sha)) is None:
                why = f"no scratch checkout of {base} could be made"
            elif not _runs_pytest(gdef.command) or not (
                cmd := TS.run_command(gdef.command, ids, where)
            ):
                why = "the unit_tests command does not run pytest"
            if why:
                return {i: _unavailable(why) for i in ids}
            outcome, ev = execute(replace(gdef, id=RUN_ID, command=f"{cmd} -rA"), where)
            return _verdicts(ids, sha, outcome, str(ev.get("output_text") or ""))

        def recheck(bug_id: str, test_id: str) -> OBS.Recheck:
            ids = list(wanted.get(bug_id) or ())
            if test_id not in ids:
                return _unavailable(f"{test_id} is not a named id of {bug_id}")
            if bug_id not in done:
                done[bug_id] = measure(ids, (bases or {}).get(bug_id) or default)
            return done[bug_id][test_id]

        yield recheck
