"""The tree-guards tier at a landing (`[merge].tree_guards`, MR-tree-guards-tier).

A branch's ci judged the base as it was then, so a whole-tree guard can be green on the branch and
on the base and red on the two together. Before git acts, `merge` runs the checks a selected ci
runs (`services.ci.tree_guards`) on the tree that would land, unless a recorded run already judged
that tree. The outcome is recorded on the item as `tree_guards`, a refused landing included.

What decides is what the landing ADDS: a failure the base shows too, with the same text, is named
and does not count. A check that gave no answer is ``unavailable``: under ``refuse`` it stops the
landing like a failure, under ``warn`` it is said. The affected tests and the shared-class rule are
GM-merge-result-verify's, not this module's."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...adapters import git as GIT
from ...core import outcome as O
from ...infra import worktree as W
from ...services import baseline_store as BS
from ...services import changes as CH
from ...services import ci_scope as CS
from ...services import gates as G
from ...services import leasekeep as LK
from ...services import logblobs as LB
from ...services.ci import runner_stages as RS
from ...services.ci import tree_guards as TG
from ...services.ci.scratch import merge_tree
from ...services.ci.types import CONFLICT
from ...services.flakes import failure_evidence
from ...services.gates import baseline_red as BR
from ...services.gates import measured as GM
from ...services.gates.runner import run_command_gate
from ...services.pins import pin_files
from ...services.testrunner.shell import single_invocation
from ...services.testselect import fail_fast
from .merge_landing import _patient
from .merge_mainred import _LOG_PATHS, _proof_gate

#: The gate id the outcome is recorded under: no pipeline lists it, so it settles no other gate.
GATE_ID = "tree_guards"
PASSED, FAILED, UNAVAILABLE = "passed", "failed", "unavailable"
#: Failing ids a message names before "...".
SHOWN = 5


@dataclass
class _Found:
    """What the checks said of one landing."""

    outcome: str = PASSED
    why: str = ""
    #: failures the base shows too
    already: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def note(self, outcome: str, why: str) -> None:
        """Add one check's answer: a failure outranks no answer, which outranks a pass."""
        rank = (PASSED, UNAVAILABLE, FAILED)
        if rank.index(outcome) > rank.index(self.outcome):
            self.outcome = outcome
        self.why = "; ".join(filter(None, [self.why, why]))


@dataclass(frozen=True)
class _Run:
    """What every step of one judgement needs."""

    repo: Path
    cfg: Any
    target: str  #: the base commit the branch is judged against
    tick: Any  #: ``(renew the lease, every seconds)`` or None


def _may_have_checks(run: _Run, source: str) -> bool:
    """Whether either side of the landing holds anything the tier names; True when git cannot
    say. Asked before a scratch tree is made, so a project without a tier pays nothing."""
    for ref in (run.target, source):
        listed = GIT.paths(run.repo, "ls-tree", "-r", "--name-only", ref)
        if listed is None or TG.declared(run.cfg, listed):
            return True
    return False


def _some(names: list[str]) -> str:
    return ", ".join(names[:SHOWN]) + (" ..." if len(names) > SHOWN else "")


def _suite(repo: Path, cfg, tree: Path) -> str:
    """The project's test command the guard files are narrowed from: the one ci narrows from (the
    pre-commit `tests` hook, else `[ci].command`), so both build the same checks; the unit_tests
    gate's command only where neither exists."""
    unit = G.load_gates(repo, cfg).get("unit_tests")
    found = CS.tests_entry(tree) or cfg.ci.command.strip()
    return found or (unit.command if unit is not None else "")


def _only_log(paths: list[str] | None) -> bool:
    return paths is not None and all(p.startswith(_LOG_PATHS) for p in paths)


def _same_tree(repo: Path, one: str, other: str) -> bool:
    """Whether two trees differ in ddflow's own log at most; False when git cannot tell."""
    if not one or not other:
        return False
    return _only_log(GIT.paths(repo, "diff", "--name-only", one, other))


def _judged(rec, checks: list[TG.Check]) -> str:
    """The tree on which the recorded outcome ``rec`` shows every one of ``checks`` passed, or
    "". A whole-suite run says which of them it held itself; nothing is read off the
    configuration of now, which may not be the one it ran under."""
    evidence = (rec.evidence or {}) if rec is not None else {}
    scope = LB.value(evidence, "ci_scope")
    run = LB.value(evidence, "ci_run")
    if not isinstance(scope, dict) or not isinstance(run, dict):
        return ""
    if scope.get("scope") == "full":
        held = [c for c in checks if c.held]
        if rec.outcome != PASSED or (held and scope.get("holds") != TG.digest(held)):
            return ""
        checks = [c for c in checks if not c.held]
    ran, tier = scope.get("ran") or {}, scope.get("tree_guards") or {}
    same = not checks or tier.get("digest") == TG.digest(checks)
    passed = same and all(ran.get(c.id) is True for c in checks)
    return str(run.get("tree") or "") if passed else ""


def _covered(run: _Run, it, checks: list[TG.Check], landing: str) -> bool:
    """Whether a recorded run already passed ``checks`` on the tree ``landing``. One that passed
    because the base failed too says nothing of another base, which may not fail any more."""
    if _same_tree(run.repo, _judged(it.gates.get("ci"), checks), landing):
        return True
    rec = it.gates.get(GATE_ID)
    if rec is None or rec.outcome != PASSED:
        return False
    seen = rec.evidence or {}
    if LB.value(seen, "already_failing") and not _same_tree(
        run.repo, str(LB.value(seen, "base_sha") or ""), run.target
    ):
        return False
    same_set = LB.value(seen, "digest") == TG.digest(checks)
    return same_set and _same_tree(run.repo, str(LB.value(seen, "tree") or ""), landing)


def _tests_failed(run: _Run, check: TG.Check, tree: Path, suite: str, output: str, found: _Found):
    """Settle a failed guard-test stage: each failing id is run on the base, and one that passes
    there or fails differently is the landing's own."""
    ev = failure_evidence(output, run.cfg)
    ids = list(ev.get("failed_tests") or [])
    # the guards ran with the suite's fail-fast lifted, and the base is asked the same way
    suite, why = TG.every_test(run.cfg, suite, tree)
    if why or fail_fast(check.command, cfg=run.cfg, root=tree):
        found.note(
            FAILED,
            f"{check.id}: {_some(ids)}; {why or 'the guards stopped at their first failure'}, so what else fails is unknown",
        )
        return
    if not ids or ev.get("failed_tests_more"):
        found.note(FAILED, f"{check.id} failed and not every failing test could be named")
        return
    gdef = G.load_gates(run.repo, run.cfg).get("unit_tests")
    if gdef is None:
        found.note(FAILED, f"{check.id}: {_some(ids)} (no unit_tests gate to run the base with)")
        return
    tick, every = run.tick or (None, 0)
    on_base = BR.on_base(
        run.repo,
        run.target,
        replace(gdef, command=suite),
        ids,
        lambda gate, cwd: run_command_gate(gate, cwd, cfg=run.cfg, on_tick=tick, tick_s=every),
        int(run.cfg.gates.baseline_cache_ttl_s),
        tree,
        BR._failure_sigs(ev),
    )
    _weigh(check, ids, on_base, found)


def _weigh(check: TG.Check, ids: list[str], on_base: dict, found: _Found) -> None:
    """Sort the failing ``ids`` by what the base said: the same failure text on both sides is
    main's; a failure the base fails too with a text missing on either side proves nothing; one the
    base could not run is unknown; any other is the landing's own."""
    failing = set(on_base.get("still_failing") or ())
    unproven = set(on_base.get("uncompared") or ()) & failing
    still = failing - unproven
    blind = [i for i in on_base.get("unmeasured") or () if i not in failing]
    new = [i for i in ids if i not in failing and i not in blind]
    found.already += [i for i in ids if i in still]
    if new:
        found.note(FAILED, f"{check.id}: {_some(new)}")
    if blind:
        found.note(UNAVAILABLE, f"{check.id}: {_some(blind)} could not be run on the base")
    if seen := [i for i in ids if i in unproven]:
        why = "fail on the base too, but their failure texts could not be compared"
        found.note(UNAVAILABLE, f"{check.id}: {_some(seen)} {why}")


def _command_failed(run: _Run, check: TG.Check, output: str, found: _Found) -> None:
    """Settle a failed command: the same output on the base alone is the base's own failure. Only
    for one invocation: in `a && b` a failing `a` leaves `b` unrun on both sides, so the same output
    says nothing of what `b` would have found."""
    if single_invocation(check.command.removeprefix("SKIP= ")) is None:
        tail = [ln.strip() for ln in output.splitlines() if ln.strip()][-SHOWN:]
        found.note(
            FAILED, f"{check.id} failed (a compound command: main is not asked): {' | '.join(tail)}"
        )
        return
    with merge_tree(run.repo, run.target, "") as (base_tree, why):
        if base_tree is None:
            found.note(FAILED, f"{check.id} failed (the base could not be checked: {why})")
            return
        scope, _last, said = RS.run_tree_checks(
            run.cfg, base_tree, [check], int(run.cfg.ci.timeout_s), run.tick
        )
    same = scope.ok.get(check.id) is False and BS.digest_of(said) == BS.digest_of(output)
    if same and check.id not in scope.unran:
        found.already.append(check.id)
        return
    tail = [ln.strip() for ln in output.splitlines() if ln.strip()][-SHOWN:]
    found.note(FAILED, f"{check.id} failed: {' | '.join(tail)}")


def _judge(run: _Run, it, source: str) -> _Found | None:
    """What the checks say of ``source`` merged with the base; None when the project declares no
    tier or the two conflict (git's own merge refuses that and says where)."""
    with merge_tree(run.repo, source, run.target, lambda: pin_files(run.repo, run.cfg)) as made:
        tree, why = made
        if tree is None:
            if getattr(why, "kind", "") == CONFLICT:
                return None
            return _Found(UNAVAILABLE, str(why), evidence={"sha": source})
        suite = _suite(run.repo, run.cfg, tree)
        checks = TG.checks(run.cfg, tree, suite)
        if not checks:
            return None
        landing = W.git(tree, "rev-parse", "HEAD^{tree}").out.strip()
        if _covered(run, it, checks, landing):
            return _Found(evidence={"covered": True})
        return _run_checks(run, checks, tree, suite, landing, source)


def _run_checks(run: _Run, checks, tree: Path, suite: str, landing: str, source: str) -> _Found:
    found, states, tests = _Found(), {}, None
    for check in checks:
        scope, last, output = RS.run_tree_checks(
            run.cfg, tree, [check], int(run.cfg.ci.timeout_s), run.tick
        )
        if scope.tree_tests is not None:
            tests = (tests or 0) + scope.tree_tests
        if check.id in scope.unran:
            states[check.id] = UNAVAILABLE
            found.note(UNAVAILABLE, f"{check.id} gave no answer: {last.reason or last.code}")
        elif scope.ok.get(check.id):
            states[check.id] = PASSED
        else:
            states[check.id] = FAILED
            if check.tests:
                _tests_failed(run, check, tree, suite, output, found)
            else:
                _command_failed(run, check, output, found)
    found.evidence = {
        "sha": source,
        "base_sha": run.target,
        "tree": landing,
        "checks": states,
        "files": sum(len(c.files) for c in checks),
        "tests": tests,
        "digest": TG.digest(checks),
        "already_failing": found.already,
    }
    return found


def _moved(repo: Path, judged: str, now: str) -> bool:
    """Whether the base is no longer the one judged, but for ddflow's own log; so is an unknown one."""
    return now != judged and not _only_log(
        CH.changed_paths(repo, judged, tip=now, include=("committed",), fork=False) if now else None
    )


def base_moved(repo: Path, cfg, item: str, base: str, judged: str, say) -> O.Outcome | None:
    """Asked with the merge lock held, right before git acts: the refusal when ``base`` is not the
    commit the checks ``judged`` ("" when none ran) any more. Another lane landed while this one
    waited, so nobody checked what would land; the merge run again does (operator, Q069ec0f03a)."""
    if not judged or not _moved(repo, judged, W.rev(repo, base)):
        return None
    why = f"{base} moved after the whole-tree checks, so they did not judge what would land"
    if cfg.merge.tree_guards == "refuse":
        return O.refused(
            "worktree.merged",
            f"cannot merge {item}: {why}; nothing was merged. Run `ddflow merge {item}` again: it "
            "checks it with the new one.",
            id=item,
            sha="",
            dirty=[],
        )
    say(f"{why}. It lands ([merge].tree_guards = warn; refuse stops it)")
    return None


def _still_the_base(run: _Run, base: str, found: _Found) -> None:
    """The base may have moved while the checks ran: what would land was then not judged."""
    if _moved(run.repo, run.target, W.rev(run.repo, base)):
        found.note(UNAVAILABLE, f"{base} moved during the run, so what would land was not judged")


def _record(log, repo: Path, cfg, it, found: _Found, say) -> None:
    """Write the outcome on the item. Never stops the merge: a record that could not be written
    is said."""
    note = found.why or (
        f"already failing on the base: {_some(found.already)}" if found.already else "all passed"
    )
    try:
        GM.record_measured(
            _patient(log, cfg), cfg, repo, it, GATE_ID, found.outcome,
            gates=G.load_gates(repo, cfg), reason="" if found.outcome == PASSED else found.why,
            evidence={"note": note, **found.evidence},
        )  # fmt: skip
    except (ValueError, OSError, TimeoutError) as err:
        say(f"whole-tree checks: the outcome was NOT recorded for {it.id} ({err})")


def _refusal(item: str, base: str, found: _Found) -> O.Outcome:
    again = (
        f"Run `ddflow sync` in the worktree, fix it, commit, run `ddflow gate run {item} ci`, "
        "then merge again"
        if found.outcome == FAILED
        else "Clear what stopped it, then run the merge again"
    )
    return O.refused(
        "worktree.merged",
        f"cannot merge {item}: the whole-tree checks {found.outcome} on it merged with {base}: "
        f"{found.why}. {again}; nothing was merged. ([merge].tree_guards = warn lands it and only "
        "says so; `ddflow ci run --list-guards` prints the checks.)",
        id=item,
        sha="",
        dirty=[],
    )


def _tree_guards(
    repo: Path, cfg, log, it, base: str, source: str, say
) -> tuple[O.Outcome | None, str]:
    """The refusal `[merge].tree_guards` makes of landing ``source`` on ``base``, or None; and the
    base commit it was judged against ("" when there was nothing to check)."""
    target = W.rev(repo, base)
    if cfg.merge.tree_guards == "off" or not target or not source:
        return None, ""
    every = max(1, cfg.lease.heartbeat_s)
    renew = LK.ticker(log, cfg, it, every)
    run = _Run(repo, cfg, target, (renew, every) if renew else None)
    if not _may_have_checks(run, source):
        return None, ""
    found = _judge(run, it, source)
    if found is None:
        return None, target
    if found.evidence.get("covered"):
        say("whole-tree checks: passed by a recorded run on the same tree")
        return None, target
    _still_the_base(run, base, found)
    _record(log, repo, cfg, it, found, say)
    if found.already:
        say(f"whole-tree checks: already failing on {base}: {_some(found.already)}")
    if found.outcome == PASSED:
        return None, target
    if cfg.merge.tree_guards == "refuse":
        return _refusal(it.id, base, found), target
    say(
        f"whole-tree checks {found.outcome} on {it.id} merged with {base}: {found.why}. It lands "
        "([merge].tree_guards = warn; refuse stops it)"
    )
    return None, target


def _before_landing(repo: Path, cfg, log, st, it, item: str, base: str, source: str, say):
    """What must hold before git lands ``source``: the whole-tree checks on the merge result, then
    the red-main proof (`_proof_gate`): ``(proof, refusal, base commit the checks judged)``. The merge queue's
    own run of the suite is recorded on the item, so it covers the checks while the base stands
    where that run found it, and only then."""
    refused, judged = _tree_guards(repo, cfg, log, it, base, source, say or (lambda _line: None))
    if refused is not None:
        return None, refused, judged
    return *_proof_gate(repo, cfg, log, st, it, item, base, source, say), judged
