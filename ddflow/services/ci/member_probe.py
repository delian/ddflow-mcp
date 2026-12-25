"""Which merged change broke a failing test (CL-member-probe).

Only the failing test ids are run, never the suite, on subsets of the merged range: the commit
before it plus the chosen changes, in a throwaway worktree (`ci.scratch.merge_tree`). The search
is `services.bisect.ddmin`; there is no second one.

Nothing is cleared on a guess. ``found`` -- the only state that names culprits and clears the
rest -- needs a confirmed failure with them, and a pass of every other change together. A subset
that cannot be built, a run that could not be made, a failure that does not repeat and a spent
probe cap each leave every change a suspect. Such a search says which probes gave no verdict and
why (`member_report`); the prefixes of the range, which always build, are probed first.

Ports: git and worktrees through `infra.worktree` and `ci.scratch`; the test run is a callable
(``Runner``), by default the command-gate runner with the project's own test command.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ...config import Config
from ...infra import worktree as W
from .. import testrunner as TRN
from ..bisect import ddmin
from ..gates import runner as G
from ..gates.defs import GateDef
from . import member_report as MR
from .landing_order import out_of_line
from .member_birth import born_at, cleared_blind
from .member_report import Probe
from .scratch import merge_tree, scratch_git

FOUND = "found"
#: Subsets that could not be built or run stopped the search short of an answer.
UNDECIDED = "undecided"
#: The whole range passes, or a failure did not repeat: flaky, or not from these commits.
NOT_REPRODUCIBLE = "not_reproducible"
#: The ids already fail on the commit before the range.
PREEXISTING = "preexisting"
CAP = "cap_reached"
UNAVAILABLE = "unavailable"

#: The id the probe run goes by: not `unit_tests`, whose results are cached by content.
GATE_ID = "member_probe"
#: What a commit may change and still be no change of behaviour: ddflow's own records. The rest
#: of `.ddflow/` (its config, its rules) can change what the tests do.
_RECORDS = (".ddflow/events/", ".ddflow/blobs/")

#: ``run(tree, ids)``: True passed, False failed, None could not tell.
Runner = Callable[[Path, list[str]], "bool | None"]
#: ``present(tree, ids)``: True when the tree has every one of the failing tests, False when it
#: lacks one, None when that could not be told (a collection that did not finish).
Present = Callable[[Path, list[str]], "bool | None"]


@dataclass(frozen=True)
class Member:
    """One change of the range: who it is, and the commit that landed it."""

    name: str
    sha: str


@dataclass(frozen=True)
class Culprit:
    state: str
    why: str
    culprits: tuple[str, ...] = ()
    #: Shown to pass without the culprits (``found`` only).
    cleared: tuple[str, ...] = ()
    #: Every change that may be to blame when the search could not say.
    suspects: tuple[str, ...] = ()
    probes: int = 0
    failing: tuple[str, ...] = ()
    #: Changes the culprits need only because they add the failing test (``found`` only).
    context: tuple[str, ...] = ()
    #: Every probe made, the unbuildable and unrun ones with their reason.
    probes_run: tuple[Probe, ...] = ()
    #: A change where the prefixes start to fail: a lead, never a verdict by itself.
    first_bad: str = ""


class RangeError(ValueError):
    """The range itself is wrong (not one line of history): a request error, not a failed run."""


class _Stop(Exception):
    def __init__(self, state: str, why: str) -> None:
        super().__init__(why)
        self.state, self.why = state, why


def _pick(tree: Path, sha: str) -> str:
    """Cherry-pick ``sha``: "" when it applied, else why not."""
    parents = W.git(tree, "rev-list", "--parents", "-n", "1", sha).out.split()[1:]
    mainline = ["-m", "1"] if len(parents) > 1 else []
    got = scratch_git(
        tree, "cherry-pick", "--allow-empty", "--keep-redundant-commits", *mainline, sha
    )
    if got.ok:
        return ""
    listed = scratch_git(tree, "diff", "-z", "--name-only", "--diff-filter=U").out
    files = [f for f in listed.split("\0") if f.strip()]
    if files:
        more = f" and {len(files) - MR.SHOWN} more" if len(files) > MR.SHOWN else ""
        return f"conflicts in {', '.join(files[: MR.SHOWN])}{more}"
    said = (got.err or got.out).strip().splitlines()
    return said[0][:200] if said else f"git exited {got.code}"


class Budget:
    """The probe runs of one search, counted wherever a test command is launched: the runs
    `_Probes` makes, the fallback of the default runner and the collections of `command_present`
    all take from it, so ``--max-runs`` bounds the real work."""

    def __init__(self, cap: int) -> None:
        self.cap, self.spent = cap, 0

    def take(self) -> None:
        if self.spent >= self.cap:
            raise _Stop(CAP, f"the cap of {self.cap} probe runs is spent")
        self.spent += 1


class _Probes:
    """The bounded, remembered runs of one search."""

    def __init__(self, repo, base, members, failing, run, budget, present=None) -> None:
        self.repo, self.base, self.members = repo, base, members
        self.failing, self.run, self.budget = list(failing), run, budget
        self.present, self.asked = present, tuple(failing)
        self.unknown = False
        self._seen: dict[tuple[int, ...], bool | None] = {}
        self._confirmed: set[tuple[int, ...]] = set()
        self.trail: list[Probe] = []
        self.first_bad = ""
        self._at: tuple[int, ...] = ()

    def _note(self, outcome: str, reason: str = "") -> None:
        subset = tuple(self.members[i].name for i in self._at)
        self.trail.append(Probe(subset, outcome, reason))

    @contextmanager
    def _tree(self, chosen: tuple[int, ...]) -> Iterator[Path | None]:
        """A worktree of the base plus the ``chosen`` changes, None when it cannot be built (a
        change that needs one left out is unknown, never bad)."""
        # A prefix of the range is a commit that exists: check it out as it landed.
        prefix = chosen == tuple(range(len(chosen)))
        start = (self.members[chosen[-1]].sha if chosen else self.base) if prefix else self.base
        self._at = chosen
        with merge_tree(self.repo, start, "") as (tree, why):
            reason = str(why) if tree is None else ""
            if tree is not None and not prefix:
                for i in chosen:
                    if bad := _pick(tree, self.members[i].sha):
                        reason = f"cherry-pick of {self.members[i].name} {bad}"
                        break
            if reason:
                self._note(MR.UNBUILDABLE, reason)
            yield None if reason else tree

    def _ran(self, tree: Path, ids: list[str]) -> bool | None:
        """One bounded run of ``ids`` in ``tree``: every run of the search counts against the cap."""
        self.budget.take()
        got = self.run(tree, ids)
        if got is None:
            said = str(getattr(self.run, "why", "") or "")
            self._note(MR.UNRUN, said or "the test run could not tell pass from fail")
        else:
            self._note(MR.PASSED if got else MR.FAILED)
        return got

    def _stable(self, tree: Path, ids: list[str]) -> bool | None:
        """`_ran` twice: a verdict that does not repeat is a flake, which blames and clears
        nobody. Used wherever one observation could decide who is a culprit."""
        first = self._ran(tree, ids)
        if first is None:
            return None
        second = self._ran(tree, ids)
        if second is not None and second != first:
            raise _Stop(NOT_REPRODUCIBLE, "a run of the context check did not repeat: flaky")
        return first if second is not None else None

    def stable_at(self, chosen: tuple[int, ...], one: str) -> bool | None:
        """`_stable` of ``one`` in the tree of ``chosen``."""
        with self._tree(chosen) as tree:
            return None if tree is None else self._stable(tree, [one])

    def _once(self, chosen: tuple[int, ...]) -> bool | None:
        with self._tree(chosen) as tree:
            return None if tree is None else self._ran(tree, self.failing)

    def _before(self, one: str) -> bool:
        """Whether ``one`` passes before the range: two runs in the same tree, which must
        agree. A pass keeps the id in the search and a failure drops it, so neither may be luck."""
        with self._tree(()) as tree:
            if tree is None:
                raise _Stop(UNAVAILABLE, "the commit before the range cannot be built")
            first = self._ran(tree, [one])
            second = self._ran(tree, [one]) if first is not None else None
        if first is None or second is None:
            raise _Stop(UNDECIDED, f"{one} could not be run before the range")
        if first != second:
            raise _Stop(NOT_REPRODUCIBLE, f"{one} did not repeat before the range: flaky")
        return first

    def narrow_to_new_failures(self) -> None:
        """Keep only the ids that pass before the range; `_Stop` PREEXISTING when none does and
        UNDECIDED when one could not be run alone. The caches belong to the old id list."""
        new = [one for one in self.failing if self._before(one)]
        if not new:
            raise _Stop(PREEXISTING, "the failing tests already fail before the range")
        self.failing = new
        self._seen.clear()
        self._confirmed.clear()

    def failing_at(self, found: list[int]) -> list[str]:
        """The ids that fail with all of ``found`` in: the ones a context change may only supply.
        An id the tree does not have fails nowhere."""
        with self._tree(tuple(found)) as tree:
            if tree is None:
                raise _Stop(UNDECIDED, "the culprits cannot be built together")
            failing = []
            for one in self.failing:
                here = self.present(tree, [one]) if self.present is not None else True
                if here is None:
                    raise _Stop(UNDECIDED, f"whether {one} exists could not be told")
                if not here:
                    continue
                got = self._stable(tree, [one])
                if got is None:
                    raise _Stop(UNDECIDED, "a failing test could not be run alone")
                if got is False:
                    failing.append(one)
        return failing

    def provides_test(self, found: list[int], member: int) -> bool:
        """Whether ``member`` only supplies failing tests: alone it passes, a test that fails with
        ``found`` is absent without it, and every such test that is still there keeps failing.
        It is then context, not a culprit. One that leaves a failing test present and passing is
        needed for that failure."""
        if self.present is None:
            return False
        alone = self.confirmed_pass((member,))
        if alone is None:
            raise _Stop(UNDECIDED, "a change could not be run alone to tell it from the test")
        if alone is False:
            return False  # alone it already fails: it adds a failing test, or breaks one
        failing = self.failing_at(found)
        with self._tree(tuple(i for i in found if i != member)) as tree:
            if tree is None:
                raise _Stop(UNDECIDED, "the other culprits cannot be built without it")
            absent = False
            for one in failing:
                here = self.present(tree, [one])
                if here is None:
                    raise _Stop(UNDECIDED, f"whether {one} exists could not be told")
                if not here:
                    absent = True  # it supplies this one
                    continue
                got = self._stable(tree, [one])
                if got is None:
                    raise _Stop(UNDECIDED, f"{one} could not be run without the change")
                if got:
                    return False  # present and passing without it: needed for this failure
            return absent

    def passes(self, chosen: Sequence[int]) -> bool | None:
        key = tuple(chosen)
        if key not in self._seen:
            got = self._once(key)
            if got is False:  # a bad verdict is run once more: a flake blames nobody
                again = self._once(key)
                if again is True:
                    raise _Stop(NOT_REPRODUCIBLE, "a failure did not repeat: the test is flaky")
                got = again
            self._seen[key] = got
        return self._seen[key]

    def confirmed_pass(self, chosen: Sequence[int]) -> bool | None:
        """`passes`, run once more when it passed: a pass that clears somebody must not be a
        lucky one. A subset whose pass was confirmed is not run again."""
        key = tuple(chosen)
        got = self.passes(key)
        if got is not True or key in self._confirmed:
            return got
        again = self._once(key)
        if again is False:
            raise _Stop(NOT_REPRODUCIBLE, "a pass did not repeat: the test is flaky")
        if again is True:
            self._confirmed.add(key)
        return again

    def fails(self, chosen: Sequence[int]) -> bool:
        got = self.passes(chosen)
        self.unknown = self.unknown or got is None
        return got is False


def _minimal(probes: _Probes, hit: list[int]) -> list[int]:
    """``hit`` with every member shown necessary: leaving any one out passes, and that pass is
    confirmed. A single lucky pass during the search must not leave an innocent change in."""
    again = True
    while again and len(hit) > 1:
        again = False
        for member in hit:
            smaller = [i for i in hit if i != member]
            got = probes.confirmed_pass(smaller)
            if got is None:
                raise _Stop(UNDECIDED, "a culprit could not be confirmed as necessary")
            if got is False:  # the rest still fails alone: this one was no culprit
                hit, again = smaller, True
                break
    return hit


def _first_bad(probes: _Probes, count: int) -> int | None:
    """The index of a change where the prefixes turn from passing to failing, by binary search
    between the empty one (passes) and the whole range (fails): the first failure when it is
    monotone. Prefixes are commits of the range, so they always build. None when a prefix could
    not be run or its pass did not hold."""
    good, bad = 0, count
    while bad - good > 1:
        mid = (good + bad) // 2
        got = probes.passes(range(mid))
        if got is None:
            return None
        good, bad = (mid, bad) if got else (good, mid)
    if good and probes.confirmed_pass(range(good)) is not True:
        return None
    return bad - 1


def _search(probes: _Probes, everything: list[int]) -> list[int]:
    """The indexes of every culprit; `_Stop` when no honest answer can be given."""
    whole = probes.passes(everything)
    if whole is None:
        raise _Stop(UNAVAILABLE, "the failing tests could not be run on the tested commit")
    if whole:
        raise _Stop(NOT_REPRODUCIBLE, "the failing tests pass on the tested commit")
    before = probes.confirmed_pass(())
    if before is None:
        raise _Stop(UNAVAILABLE, "the failing tests could not be run before the range")
    if not before:
        # Some of the ids may fail before the range and others only after it: look at the
        # ones that passed before, and say nothing of the rest.
        probes.narrow_to_new_failures()
        whole = probes.passes(everything)
        if whole is None:
            raise _Stop(UNAVAILABLE, "the new failures could not be run on the tested commit")
        if whole:
            raise _Stop(NOT_REPRODUCIBLE, "the new failures pass on the tested commit")
        if probes.confirmed_pass(()) is not True:
            raise _Stop(UNDECIDED, "the new failures could not be told from the old ones")
    found: list[int] = []
    first = _first_bad(probes, len(everything))
    if first is not None:
        probes.first_bad = probes.members[first].name
        # It alone fails: a culprit without building any other subset. The loop below still
        # demands that everything else passes together.
        if probes.passes((first,)) is False:
            found.append(first)
    # One culprit set at a time, until what is left passes together: two independent
    # breakages must both be named before anyone is cleared.
    while True:
        rest = [i for i in everything if i not in found]
        got = probes.confirmed_pass(rest)
        if got is None:
            raise _Stop(UNDECIDED, "the other changes cannot be built without the culprit")
        if got:
            return sorted(found)
        hit = ddmin(rest, probes.fails)
        if probes.unknown:
            raise _Stop(UNDECIDED, "some subsets could not be built or run")
        found += _minimal(probes, hit)


def _since_birth(probes: _Probes, max_probes: int, report_chars: int) -> Culprit | None:
    """The search from the change that completed the failing tests on, when they were added in the
    range and passed there: what broke them came after. None when they were not."""
    members, names = probes.members, tuple(m.name for m in probes.members)
    born = born_at(probes, len(members), probes.failing) or 0
    if not 0 < born < len(members) or probes.confirmed_pass(range(born)) is not True:
        return None
    later = probe_members(
        probes.repo,
        members[born - 1].sha,
        members[born:],
        probes.failing,
        probes.run,
        max_probes=max_probes,
        present=probes.present,
        budget=probes.budget,
        report_chars=report_chars,
    )
    if later.state != FOUND:
        return later
    # the change that completed the tests only provides them: context, as in `probe_members`
    return replace(
        later,
        cleared=(*names[: born - 1], *later.cleared),
        context=(names[born - 1], *later.context),
    )


def _not_blind(probes: _Probes, found: Sequence[int]) -> None:
    """`_Stop` UNDECIDED when the others were cleared on a tree that lacks a failing test."""
    if blind := cleared_blind(probes, len(probes.members), found):
        raise _Stop(
            UNDECIDED,
            f"{blind} was added in the range and passed then: the other changes were only seen to "
            "pass without it",
        )


def _stopped(probes: _Probes, stop: _Stop, report_chars: int) -> Culprit:
    """The answer of a search that ended without one: every change stays a suspect."""
    why = stop.why
    if stop.state in (UNDECIDED, UNAVAILABLE, CAP, NOT_REPRODUCIBLE):
        why = MR.report(
            why,
            probes.trail,
            first_bad=probes.first_bad,
            failing=probes.failing,
            chars=report_chars,
            capped=stop.state == CAP,
        )
    return Culprit(
        stop.state,
        why,
        suspects=() if stop.state == PREEXISTING else tuple(m.name for m in probes.members),
        probes=probes.budget.spent,
        failing=probes.asked,
        probes_run=tuple(probes.trail),
        first_bad=probes.first_bad,
    )


def probe_members(
    repo: Path,
    base_sha: str,
    members: Sequence[Member],
    failing: Sequence[str],
    run: Runner,
    *,
    max_probes: int = 200,
    present: Present | None = None,
    budget: Budget | None = None,
    report_chars: int = MR.REPORT_CHARS,
) -> Culprit:
    """Which of ``members`` (oldest first, all after ``base_sha``) make ``failing`` fail."""
    names = tuple(m.name for m in members)
    ids = tuple(failing)
    if not members or not ids:
        return Culprit(UNAVAILABLE, "no change or no failing test to probe", suspects=names)
    if stray := out_of_line(repo, base_sha, [m.sha for m in members]):
        # a prefix would be checked out as "all the earlier ones", which it would not contain
        name = next(m.name for m in members if m.sha == stray)
        why = f"the changes are not in landing order: {name} does not contain the one before it"
        return Culprit(UNAVAILABLE, why, suspects=names, failing=ids)
    budget = budget if budget is not None else Budget(max_probes)
    probes = _Probes(repo, base_sha, list(members), ids, run, budget, present)
    try:
        later = _since_birth(probes, max_probes, report_chars)
        if later is not None:
            return later
        found = _search(probes, list(range(len(members))))
        _not_blind(probes, found)
        # A change without which the test is not even there only provides it: it is context,
        # and blaming it would send the developer to a passing test addition. The checks that
        # tell may hit the cap or a flake like any other probe.
        context = [i for i in found if len(found) > 1 and probes.provides_test(found, i)]
    except _Stop as stop:
        return _stopped(probes, stop, report_chars)
    if len(context) == len(found):
        context = []
    bad = tuple(names[i] for i in found if i not in context)
    return Culprit(
        FOUND,
        f"{len(bad)} of {len(names)} change(s) make the failing tests fail",
        culprits=bad,
        context=tuple(names[i] for i in context),
        cleared=tuple(n for i, n in enumerate(names) if i not in found),
        probes=budget.spent,
        failing=ids,
        probes_run=tuple(probes.trail),
        first_bad=probes.first_bad,
    )


def split_ids(text: str) -> list[str]:
    """The test ids of a comma-separated list: a comma inside a parameter's brackets is part of
    the id (``test_x[a,b]``)."""
    out: list[str] = []
    depth, start = 0, 0
    for i, ch in enumerate(text):
        depth += (ch == "[") - (ch == "]" and depth > 0)
        if ch == "," and depth == 0:
            out.append(text[start:i])
            start = i + 1
    out.append(text[start:])
    return [t.strip() for t in out if t.strip()]


def commit_members(repo: Path, base_sha: str, head: str, names: Mapping[str, str]) -> list[Member]:
    """The first-parent commits of ``base_sha..head`` that change more than ddflow's own
    records, oldest first, each named by ``names`` (sha -> item) or its short sha."""
    ancestry = W.git(repo, "merge-base", "--is-ancestor", base_sha, head)
    if ancestry.code not in (0, 1):  # not "no": git could not answer
        raise ValueError(f"git could not tell the range apart: {ancestry.err or ancestry.out}")
    if ancestry.code == 1:
        raise RangeError(
            f"{base_sha[:12]} is not an ancestor of {head[:12]}: the range must be one line of "
            "history, or subsets would be built on a different base than the tested commit"
        )
    listed = W.git(repo, "rev-list", "--first-parent", "--reverse", f"{base_sha}..{head}")
    if not listed.ok:
        raise ValueError(
            f"git could not list {base_sha[:12]}..{head[:12]}: {listed.err or listed.out}"
        )
    oldest = listed.out.split()[:1]
    if oldest and W.rev(repo, f"{oldest[0]}^1") != base_sha:
        raise RangeError(
            f"{base_sha[:12]} is not on the first-parent line of {head[:12]}: subsets would not "
            "be the changes that landed after it"
        )
    out: list[Member] = []
    for sha in listed.out.split():
        changed = W.git(repo, "diff", "--name-only", "--no-renames", f"{sha}^1", sha)
        if changed.ok and all(p.startswith(_RECORDS) for p in changed.out.splitlines() if p):
            continue
        out.append(Member(names.get(sha) or sha[:12], sha))
    return out


def _verdict(runner: Any, outcome: str, ev: Mapping[str, Any], wanted: list[str]) -> bool | None:
    """True passed, False a ``wanted`` test is named among the failures, None could not tell:
    a failure that is none of the wanted ones, or that names nothing, is unknown, never a pass
    (the runner's own configuration can add tests, a fail-fast can stop the run, a summary can be
    off)."""
    if outcome == "passed":
        return True
    if outcome != "failed":
        return None
    named = [str(f) for f in ev.get("failed_tests") or ()]
    if any(runner.names(f, w) for f in named for w in wanted):
        return False
    # Only a failure that names a wanted test is theirs. A failing exit that names nothing could
    # be a test the runner's configuration added, or a summary that was switched off.
    return None


def _gate(runner, command, asked, tree, cfg, timeout_s, tick, tick_s):
    """``(outcome, evidence)`` of the narrowed command over ``asked``, None when there is none."""
    probe = runner.probe_command(command, asked, tree)
    if not probe:
        return None
    limit = {"timeout_s": max(1, math.ceil(timeout_s))} if timeout_s else {}
    return G.run_command_gate(
        GateDef(id=GATE_ID, command=probe, **limit),
        tree,
        cfg=cfg if cfg is not None else Config.load(tree),
        on_tick=tick,
        tick_s=tick_s,
    )


def command_runner(
    command: str,
    cfg: Config | None,
    *,
    timeout_s: float = 0,
    tick: Callable[[], None] | None = None,
    tick_s: float = 0,
    budget: Budget | None = None,
) -> Runner:
    """A `Runner` over the project's test command ``command``, narrowed to the ids asked and read
    by the test runner that recognises the command (`[test_runner]`); one nothing recognises is
    never run (the run reads None: could not tell)."""

    def unknown(why: str) -> None:
        run.why = why

    def run(tree: Path, ids: list[str]) -> bool | None:
        run.why = ""
        runner = TRN.resolve(command, cfg, tree)  # each candidate tree has its own config
        if runner is None:
            return unknown("no test runner reads the test command")
        asked = list(dict.fromkeys(a for i in ids if (a := runner.locate(tree, i))))
        if not asked:
            return True
        got = _gate(runner, command, asked, tree, cfg, timeout_s, tick, tick_s)
        if got is None:
            return unknown("the runner has no command narrowed to these ids")
        outcome, ev = got
        # "not found": an id the tree does not have yet. Ask for a coarser one, and keep matching
        # failures against the id that was asked.
        loose = runner.loosen(asked)
        if outcome == "failed" and runner.not_found(ev) and loose != asked:
            if budget is not None:
                budget.take()  # the fallback is a run of its own
            asked = loose
            got = _gate(runner, command, asked, tree, cfg, timeout_s, tick, tick_s)
            if got is None:
                return unknown("the runner has no command narrowed to these ids")
            outcome, ev = got
        if outcome == "passed" and runner.ran_nothing(str(ev.get("tail", ""))):
            return unknown("the run passed but ran no test")
        verdict = _verdict(runner, outcome, ev, ids)
        if verdict is None:
            said = str(ev.get("reason") or "").strip()[:200]
            unknown(said or f"the run {outcome} without naming an asked test")
        return verdict

    run.why = ""  # why the last run could not tell
    return run


def command_present(
    command: str, cfg: Config | None, *, timeout_s: float = 0, budget: Budget | None = None
) -> Present:
    """A `Present` over the project's test command: a test id is in the tree when the runner can
    locate it, and a parametrised case when the runner's own listing names it (a text search of
    the file cannot tell `[1]` from a `1` elsewhere). Where listing cannot be run the case reads
    as unknown (None): the search then stops undecided rather than blame or excuse a change on a
    guess."""

    def present(tree: Path, ids: list[str]) -> bool | None:
        runner = TRN.resolve(command, cfg, tree)
        if runner is None:
            return None
        if any(runner.locate(tree, i) != i for i in ids):
            return False
        cases = [i for i in ids if runner.needs_listing(i)]
        if not cases:
            return True
        files = sorted({runner.file_of(i) for i in cases})
        listing = runner.collect_command(command, files, tree)
        if not listing:
            return None
        if budget is not None:
            budget.take()  # a collection is a run of its own
        seen: list[str] = []
        limit = {"timeout_s": max(1, math.ceil(timeout_s))} if timeout_s else {}
        outcome, _ev = G.run_command_gate(
            GateDef(id=GATE_ID, command=listing, **limit),
            tree,
            cfg=cfg if cfg is not None else Config.load(tree),
            keep_output=lambda out: seen.append(out) or "",
        )
        if outcome != "passed":
            return None  # a collection that did not finish proves nothing either way
        listed = runner.listed_ids("".join(seen))
        if not listed and not runner.listing_is_exhaustive():
            return None
        missing = [c for c in cases if c not in listed]
        # a child (`TestA/sub`) of a listed id is undecided: listings stop at the parent
        undecided = [c for c in missing if any(runner.names(c, w) for w in listed)]
        if len(undecided) < len(missing):
            return False  # some id is surely absent: the conjunction is decided
        return None if undecided else True

    return present
