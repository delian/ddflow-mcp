"""`gate run`: a ci / unit_tests failure that the base branch shows too is recorded
`partial` as baseline-red (DX-gate-baseline-red). The check itself is
`services.gates.baseline_red`; this is the part that files the bug."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..infra import worktree as W
from ..services import baseline_summary as BSUM
from ..services import baseline_wire as BW
from ..services import testscope as TSC
from ..services import testselect as TS
from ..services.baseline_owner import another_kind
from ..services.bug_globs import exercised_scope
from ..services.ci import tree_guards as TG
from ..services.gates import baseline as BL
from ..services.gates import baseline_red as BR
from ..services.gates.defs import load_gates
from . import gate_passed_failures as PF
from ._base import _load
from ._dedupe import Answer
from .knowledge.bugs import bug_found


def apply(  # noqa: PLR0913, PLR0917
    repo, cfg, agent, it, gate, gdef, result, ev, rerun, fail_fast, cwd=None
) -> tuple[str, str]:
    """``(outcome, reason)``: ``partial`` plus the baseline-red reason when every failing
    test fails on the base too, else ``result`` and "". Notes the check in ``ev``.

    A command that exited 0 over output listing failing tests is settled first
    (`gate_passed_failures`): those tests are run alone, and without a passing rerun the gate
    is not ``passed``."""
    result, why = PF.apply(repo, cfg, it, gate, gdef, result, ev, rerun)
    if result != "failed":
        return result, why
    if note := _split_note(ev):
        return result, (why + "; " if why else "") + note
    # After a rerun the tests in doubt are the ones that failed ALONE, not the whole listing.
    seen = (
        {
            **ev,
            "failed_tests": ev["rerun"]["still_failing"],
            "failed_tests_more": ev["rerun"].get("failed_tests_more", 0),
        }
        if why and ev["rerun"].get("still_failing")
        else ev
    )
    ids = BR.candidate_ids(gate, gdef.command, seen, fail_fast) if result == "failed" else []
    probe, ids = _probe_and_ids(gate, gdef, repo, cfg, ev, ids)
    if not ids:
        return result, why
    base = it.base or W.default_branch(repo)
    found = BW.compare(
        repo,
        cfg,
        gate,
        base,
        probe,
        lambda: _unit_tests_def(repo, cfg),
        ids,
        rerun,
        cwd or repo,
        BR._failure_sigs(seen),
        tested=_tested_sha(gate, ev),
    )
    ev["baseline"] = found
    if not found["red"]:
        return _not_red(ev, found, base, ids, result, why)
    if unran := _guards_unran(gate, ev):
        ev["reason"] = unran
        return result, unran
    sigs = BR._failure_sigs(seen)
    bug = _linked(repo, agent, ids, sigs)
    if not bug:
        new_ids = _unowned(repo, agent, ids, sigs)
        bug = _file(repo, agent, it.id, gate, new_ids, found, _mentions(repo, agent, new_ids))
    found["bug"] = bug
    found["auto"] = BL.auto_decision(cfg, cwd or repo, base, ids, found, TSC.limits(cfg))
    reason = BR.reason_text(ids, bug)
    if note := BW.from_text(found):
        reason = f"{reason} ({note})"
    if not bug:
        not_filed = found.get("not_filed")
        if not_filed:
            reason = f"{reason}: {not_filed}"
    if why:
        ev["reason"] = reason  # the headline names the base, not the superseded "NOT a pass"
    return "partial", reason


def _tested_sha(gate: str, ev: dict[str, Any]) -> str:
    """The commit a ci run's checks ran in (`ci_run.tested_sha`), "" for any other gate or a run
    that did not record it: it names the main commit the run merged (B48c70b6773)."""
    return str((ev.get("ci_run") or {}).get("tested_sha") or "") if gate == "ci" else ""


def _split_note(ev: dict[str, Any]) -> str:
    """Notes ``baseline_split`` in ``ev`` and returns its sentence when a non-test check failed
    beside the tests: a lint failure is nobody's baseline, so the gate stays failed and names it."""
    split = BL.check_split(ev.get("checks_failed") or [], len(ev.get("failed_tests") or []))
    if split:
        ev["baseline_split"] = split
    return split.get("note", "")


def _not_red(
    ev: dict[str, Any], found: dict[str, Any], base: str, ids: list[str], result: str, why: str
) -> tuple[str, str]:
    """The outcome when the base does not show the whole failure. An id it passes or lacks is a
    new failure and fails the gate. An id it could not measure is neither: with nothing else
    to go on the gate is `unavailable`, since that run says nothing about this change."""
    if found.get("compared") is False:
        return result, why
    blind = set(found.get("unmeasured") or ())
    still = set(found.get("still_failing") or ())
    changed = list(found.get("different") or ())
    plain = [i for i in ids if i not in blind and i not in still and i not in set(changed)]
    if plain or changed:
        found["new_failures"] = (plain + changed)[: BR.SHOWN * 4]
        return (
            result,
            (why + "; " if why else "")
            + _new_reason(base, found.get("base_sha", ""), plain, changed, blind)
            + _stale(found, base),
        )
    if not blind:
        return result, why
    shown = ", ".join(sorted(blind)[: BR.SHOWN]) + (" ..." if len(blind) > BR.SHOWN else "")
    how = found.get("why") or "the run on it gave no verdict for them"
    reason = f"baseline not measured on {base} ({how}): failing here, unknown there: {shown}"
    if why:
        ev["reason"] = reason
    return "unavailable", reason


def _stale(found: dict[str, Any], base: str) -> str:
    """``; <note>`` for the facts the record adds to a new failure: ids recorded flaky on the base,
    and the exact next call for a branch that lags ``base``; "" for neither."""
    texts = [
        t
        for t in (BW.flaky_text(found, base), BW.stale_text(found, base), BW.from_text(found))
        if t
    ]
    return "".join(f"; {t}" for t in texts)


def _new_reason(
    base: str, base_sha: str, plain: list[str], changed: list[str], blind: set[str]
) -> str:
    """The reason text for ids the base does not fail as it does here: ``plain`` are not failing
    there, ``changed`` fail there too but differently (a new offender in an already-red test).
    ``base_sha`` is the commit actually measured, named beside ``base`` because ``base`` is a
    moving branch: by the time the reason is read the live tip may have changed, so the bare
    branch name no longer says which commit the comparison tested (B7c0121c0c4)."""
    where = f"{base} ({base_sha[:8]})" if base_sha else base
    parts: list[str] = []
    if plain:
        parts.append(
            f"new failure(s) not failing on {where}: {', '.join(plain[: BR.SHOWN])}"
            f"{' ...' if len(plain) > BR.SHOWN else ''}"
        )
    if changed:
        parts.append(
            f"new offender(s) in an already-red test (fails on {where} too, but "
            f"differently): {', '.join(changed[: BR.SHOWN])}"
            f"{' ...' if len(changed) > BR.SHOWN else ''}"
        )
    if blind:
        parts.append(f"{len(blind)} more could not be measured there")
    return "; ".join(parts) + " (a timing flake counts as new unless it also fails on the base)"


def _guards_unran(gate: str, ev: dict[str, Any]) -> str:
    """Why a ci run's baseline-red conclusion must not stand ("" when it may): the selected
    run had always-run guards planned (`[ci].always_tests`, `ALWAYS = True`) that never ran to a
    verdict -- the selection failed first, so they were skipped. Every selected failure being
    baseline-red would otherwise read as 'nothing new' while the guards, whose input is the whole
    code base, never got to catch a regression (B47a1dbeba0). The same holds for the whole-tree
    checks (`[ci].tree_guards`), and one that is no test run and failed blocks by itself: its
    failure is in no list of failing ids."""
    if gate != "ci":
        return ""
    scope = ev.get("ci_scope") or {}
    selected = scope.get("scope") == "selected"  # a whole suite holds the guards itself
    ran = scope.get("ran") or {}
    if selected and scope.get("always") and ran.get("always") in (None, "unavailable"):
        return _always_unran(scope)
    if selected and ran.get("selected") == "unavailable":
        return (
            "the failing tests fail on the base too (baseline-red), but the selected tests ended "
            "without saying which of them failed, so a regression in them cannot be ruled out: the "
            "run is not baseline-red"
        )
    tree = (scope.get("tree_guards") or {}).get("checks") or ()
    if dark := [c for c in tree if ran.get(c) in (None, "unavailable")]:
        return (
            "the failing tests fail on the base too (baseline-red), but the whole-tree check(s) "
            f"{', '.join(dark)} gave no verdict, so a regression in them cannot be ruled out: the "
            "run is not baseline-red"
        )
    if red := [c for c in tree if c != TG.TESTS and ran.get(c) is False]:
        knob = " ([ci].tree_guards_command)" if red == [TG.COMMAND] else ""
        return (
            f"the failing tests fail on the base too (baseline-red), but the whole-tree check(s) "
            f"{', '.join(red)}{knob} failed, and no failing test id names them: fix them, then "
            "run ci again"
        )
    return ""  # every guard ran to a verdict; a guard failure is among the failing ids


def _always_unran(scope: dict[str, Any]) -> str:
    """The sentence for always-run guards that were planned and gave no verdict."""
    guards = scope.get("always_tests") or ()
    names = ", ".join(str(g) for g in guards[: BR.SHOWN]) + (
        " ..." if len(guards) > BR.SHOWN else ""
    )
    return (
        "the selected tests failed only as the base fails them (baseline-red), but the "
        f"always-run guards never ran ({scope.get('always')} guard file(s)"
        + (f": {names}" if names else "")
        + " -- they run after the selection), so a regression in them cannot be ruled out: "
        "the run is not baseline-red"
    )


def _file(
    repo: Path, agent: str, item: str, gate: str, ids: list[str], found: dict[str, Any],
    mentioned: str = "",
) -> str:  # fmt: skip
    """File the bug of ``ids``; its id, or "" with why in ``found``. ``mentioned``: the open bug that names
    one of them about another failure, linked so that the shared name is not read as a duplicate."""
    if not ids:
        return ""
    sha = found["base_sha"]
    out = bug_found(
        repo,
        id=BR.bug_id(ids, sha),
        item=item,
        agent=agent,
        severity="high",
        tags=BSUM.TAG,
        globs=_fix_globs(repo, ids),
        summary=BSUM.summary_text(found["base"], sha, ids, item, gate),
        test_ids=list(ids),
        test_base=str(found["base"]),
        **({"answer": Answer("related", mentioned)} if mentioned else {}),
    )
    if out.exit == 0:
        return str(out.data.get("id", ""))
    # A refusal (a near-duplicate, an invalid field) is not "filed": say WHY, never a silent
    # "" that reads as "bug not filed" with nothing to act on (B-baseline-bug-not-filed-silently).
    found["not_filed"] = out.reason
    return ""


def _fix_globs(repo: Path, ids: list[str]) -> list[str]:
    """The fix task's globs: the source files the failing tests exercise plus the failing
    test files themselves (where the regression test lands) -- not the finding item's own
    globs, which are the test files only and left main-red fix tasks ineditable (B83543b98f4)."""
    tests = sorted({i.partition("::")[0] for i in ids})
    return sorted(set(exercised_scope(repo, ids)) | {t for t in tests if t})


def _unowned(
    repo: Path, agent: str, ids: list[str], sigs: dict[str, str] | None = None
) -> list[str]:
    """Only failing ids no open bug owns (``sigs``: how each failed)."""
    why = sigs or {}
    _log, _cfg, st = _load(repo, agent)
    open_bugs = [b for b in st.bugs.values() if b.open]
    return [i for i in ids if not any(_owns(b, i, why.get(i, "")) for b in open_bugs)]


def _mentions(repo: Path, agent: str, ids: list[str]) -> str:
    """An open bug whose text names one of ``ids``, "" for none."""
    _log, _cfg, st = _load(repo, agent)
    return next((b.id for b in st.bugs.values() if b.open and any(_owns(b, i) for i in ids)), "")


def _linked(repo: Path, agent: str, ids: list[str], sigs: dict[str, str] | None = None) -> str:
    """The open bug to link the whole failing set to, or "" when some id no open bug names.

    Dedup is per id, not per set (B-baseline-red-filer-piles-up): an id already named by ANY
    open bug is that bug's, so a run whose ids are each owned by (possibly different) open
    bugs files nothing new. A bug naming the whole set is returned when there is one, else
    the open bug owning the first id; each id was already linked when its own bug was filed.
    ``sigs`` says how each failed: a bug about another kind of failure owns none."""
    why = sigs or {}
    _log, _cfg, st = _load(repo, agent)
    # a bug filed for the measured tests before one that only names them
    open_bugs = sorted((b for b in st.bugs.values() if b.open), key=lambda b: not b.test_ids)
    owners = [[b for b in open_bugs if _owns(b, i, why.get(i, ""))] for i in ids]
    if not all(owners):
        return ""
    whole = [b for b in owners[0] if all(b in own for own in owners)]
    return (whole or owners[0])[0].id


def _owns(bug, test_id: str, failure: str = "") -> bool:
    """Does ``bug`` own ``test_id``: its recorded `test_ids` (B1e7a0c907f), else its summary naming the
    id, unless its text is about another kind of failure than ``failure`` (Bf3ccd61521)."""
    if bug.test_ids:
        return test_id in bug.test_ids
    text = f"{getattr(bug, 'title', '')} {bug.summary}"
    return _names(bug.summary, test_id) and not another_kind(text, failure)


def _names(text: str, test_id: str) -> bool:
    """Does ``text`` name ``test_id`` as a whole id (not inside a longer one or a path)?"""
    left = r"(?:(?<![^\s,;(`'\"\[=]))"  # start, or after a space or opening punctuation
    right = r"(?=$|[\s,;)`'\"\]]|[.:](?:\s|$))"
    return re.search(left + re.escape(test_id) + right, text) is not None


def _probe_and_ids(
    gate, gdef, repo, cfg, ev: dict[str, Any], ids: list[str]
) -> tuple[Any, list[str]]:
    """``(probe, ids)``: the gate whose command runs the failing ids on the base, and the whole
    failing list to try there. `ddflow ci run` is no pytest (its whole list is kept aside, run
    with the unit_tests command); a full-suite unit_tests failure caps its list the same way and
    keeps the whole one aside too (B69d1c0ff00)."""
    probe = gdef
    if gate == "ci":
        probe = _unit_tests_def(repo, cfg) or gdef
        ids = _ci_ids(repo, cfg, ev, ids)
        if TS.fail_fast(probe.command, cfg=cfg, root=repo):
            ids = []  # a run stopped at its first failure lists one of possibly many
    elif gate == "unit_tests":
        ids = _unit_ids(repo, ev, ids)
    return probe, ids


def _ci_ids(repo, cfg, ev: dict[str, Any], capped: list[str]) -> list[str]:
    """Every failing id of the ci run: the whole list the run kept aside as a committed blob
    (linked from ``failing_ids``), else the evidence's own when it was not cut ([] when the
    list is cut and no blob holds it)."""
    return BL.read_full(repo, ev.get("failing_ids")) or (
        capped if not ev.get("failed_tests_more") else []
    )


def _unit_ids(repo, ev: dict[str, Any], capped: list[str]) -> list[str]:
    """Every failing id of a unit_tests run whose list was cut: the whole list the run kept
    aside for its own tree (linked from ``failing_ids``), else the evidence's own when it was
    not cut ([] when the list is cut and no blob holds it)."""
    return BL.read_full(repo, ev.get("failing_ids")) or (
        capped if not ev.get("failed_tests_more") else []
    )


def _unit_tests_def(repo, cfg):
    """The gate that runs pytest: ci's failing ids are run on the base with ITS command."""
    return load_gates(repo, cfg).get("unit_tests")
