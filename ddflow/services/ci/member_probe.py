"""Which merged change broke a failing test (CL-member-probe).

Only the failing test ids are run, never the suite, on subsets of the merged range: the commit
before it plus the chosen changes, in a throwaway worktree (`ci.scratch.merge_tree`). The search
is `services.bisect.ddmin`; there is no second one.

Nothing is cleared on a guess. ``found`` -- the only state that names culprits and clears the
rest -- needs a confirmed failure with them, and a pass of every other change together. A subset
that cannot be built, a run that could not be made, a failure that does not repeat and a spent
probe cap each leave every change a suspect.

Ports: git and worktrees through `infra.worktree` and `ci.scratch`; the test run is a callable
(``Runner``), by default the command-gate runner with the project's own test command.
"""

from __future__ import annotations

import math
import re
import shlex
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...config import Config
from ...infra import worktree as W
from .. import testselect as TS
from ..bisect import ddmin
from ..gates import runner as G
from ..gates.defs import GateDef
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
#: pytest's own exit code for "tests ran and some failed".
_TESTS_FAILED = 1
#: and for "the command line is wrong": a node id the tree does not have.
_USAGE_ERROR = "4"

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


class RangeError(ValueError):
    """The range itself is wrong (not one line of history): a request error, not a failed run."""


class _Stop(Exception):
    def __init__(self, state: str, why: str) -> None:
        super().__init__(why)
        self.state, self.why = state, why


def _pick(tree: Path, sha: str) -> bool:
    parents = W.git(tree, "rev-list", "--parents", "-n", "1", sha).out.split()[1:]
    mainline = ["-m", "1"] if len(parents) > 1 else []
    return scratch_git(
        tree, "cherry-pick", "--allow-empty", "--keep-redundant-commits", *mainline, sha
    ).ok


class Budget:
    """The probe runs of one search, counted wherever a test command is launched: the runs
    `_Probes` makes, the fallback of the default runner and the collections of `pytest_present`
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
        self.present = present
        self.unknown = False
        self._seen: dict[tuple[int, ...], bool | None] = {}
        self._confirmed: set[tuple[int, ...]] = set()

    @contextmanager
    def _tree(self, chosen: tuple[int, ...]) -> Iterator[Path | None]:
        """A worktree of the base plus the ``chosen`` changes, None when it cannot be built (a
        change that needs one left out is unknown, never bad)."""
        # A prefix of the range is a commit that exists: check it out as it landed.
        prefix = chosen == tuple(range(len(chosen)))
        start = (self.members[chosen[-1]].sha if chosen else self.base) if prefix else self.base
        with merge_tree(self.repo, start, "") as (tree, _why):
            built = tree is not None and (
                prefix or all(_pick(tree, self.members[i].sha) for i in chosen)
            )
            yield tree if built else None

    def _ran(self, tree: Path, ids: list[str]) -> bool | None:
        """One bounded run of ``ids`` in ``tree``: every run of the search counts against the cap."""
        self.budget.take()
        return self.run(tree, ids)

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
) -> Culprit:
    """Which of ``members`` (oldest first, all after ``base_sha``) make ``failing`` fail."""
    names = tuple(m.name for m in members)
    ids = tuple(failing)
    if not members or not ids:
        return Culprit(UNAVAILABLE, "no change or no failing test to probe", suspects=names)
    budget = budget if budget is not None else Budget(max_probes)
    probes = _Probes(repo, base_sha, list(members), ids, run, budget, present)
    try:
        found = _search(probes, list(range(len(members))))
        # A change without which the test is not even there only provides it: it is context,
        # and blaming it would send the developer to a passing test addition. The checks that
        # tell may hit the cap or a flake like any other probe.
        context = [i for i in found if len(found) > 1 and probes.provides_test(found, i)]
    except _Stop as stop:
        suspects = () if stop.state == PREEXISTING else names
        return Culprit(stop.state, stop.why, suspects=suspects, probes=budget.spent, failing=ids)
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


def _asked(tree: Path, test_id: str) -> str:
    """What to hand pytest for ``test_id`` in ``tree``: "" when its file is not there (the
    change that adds it is left out, so there is nothing to fail); the file when the test's
    name is not in it, so a file that no longer loads still fails and a file that merely lacks
    the test does not read as pytest's "not found"; else the id itself."""
    path, _, rest = test_id.partition("::")
    file = tree / path
    if not file.is_file():
        return ""
    if not rest:
        return test_id
    name = rest.rsplit("::", 1)[-1].split("[", 1)[0]
    text = file.read_text(encoding="utf-8", errors="replace")
    return test_id if re.search(rf"\b{re.escape(name)}\b", text) else path


def _is_wanted(failed: str, wanted: str) -> bool:
    """Whether the failure pytest names is the test (or file) that was asked about."""
    path = wanted.partition("::")[0]
    if failed == path:
        return True  # the whole file did not load
    if "::" not in wanted:
        return failed.partition("::")[0] == path
    return failed == wanted or failed.startswith((f"{wanted}[", f"{wanted}::"))


def _verdict(outcome: str, ev: Mapping[str, Any], wanted: list[str]) -> bool | None:
    """True passed, False a ``wanted`` test is named among the failures, None could not tell:
    a failure that is none of the wanted ones, or that names nothing, is unknown, never a pass
    (pytest's own configuration can add tests, `-x` can stop the run, a summary can be off)."""
    if outcome == "passed":
        return True
    if outcome != "failed":
        return None
    named = [str(f) for f in ev.get("failed_tests") or ()]
    if any(_is_wanted(f, w) for f in named for w in wanted):
        return False
    # Only a failure that names a wanted test is theirs. An exit 1 that names nothing could be
    # a test pytest's own configuration added (`addopts`), or a summary that was switched off.
    return None


def _names_pytest(command: str) -> bool:
    """Whether ``command`` names pytest at all: `TS.run_command` would otherwise put plain pytest
    in the command's place. The launcher is the command's own business."""
    return TS.runs_pytest(command)


def _without_deselect(command: str) -> str:
    """``command`` minus `--deselect` options: a test named as a victim must run, and a
    deselected one would pass vacuously and clear the change that broke it."""
    words = shlex.split(command)
    kept: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
        elif word == "--deselect":
            skip = True
        elif not word.startswith("--deselect="):
            kept.append(word)
    return shlex.join(kept)


def _gate(command, asked, tree, cfg, timeout_s, tick, tick_s):
    """``(outcome, evidence)`` of the narrowed command over ``asked``, None when there is none."""
    narrowed = TS.run_command(command, asked, tree)
    if not narrowed:
        return None
    narrowed = f"{_without_deselect(narrowed)} --rootdir={shlex.quote(str(tree))}"
    limit = {"timeout_s": max(1, math.ceil(timeout_s))} if timeout_s else {}
    return G.run_command_gate(
        GateDef(id=GATE_ID, command=f"{narrowed} -m '' -k ''", **limit),
        tree,
        cfg=cfg if cfg is not None else Config.load(tree),
        on_tick=tick,
        tick_s=tick_s,
    )


def pytest_runner(
    command: str,
    cfg: Config | None,
    *,
    timeout_s: float = 0,
    tick: Callable[[], None] | None = None,
    tick_s: float = 0,
    budget: Budget | None = None,
) -> Runner:
    """A `Runner` over the project's test command ``command``, narrowed to the ids asked."""

    def run(tree: Path, ids: list[str]) -> bool | None:
        asked = list(dict.fromkeys(a for i in ids if (a := _asked(tree, i))))
        if not asked:
            return True
        if not _names_pytest(command):
            return None  # `TS.run_command` would put plain pytest in place of a wrapper
        got = _gate(command, asked, tree, cfg, timeout_s, tick, tick_s)
        if got is None:
            return None
        outcome, ev = got
        # pytest's "not found" (exit 4): a parameter the tree does not have yet. Ask for the
        # test itself instead, and keep matching failures against the parameter that was asked.
        loose = list(dict.fromkeys(a.split("[", 1)[0] for a in asked))
        if outcome == "failed" and str(ev.get("exit")) == _USAGE_ERROR and loose != asked:
            if budget is not None:
                budget.take()  # the fallback is a run of its own
            asked = loose
            got = _gate(command, asked, tree, cfg, timeout_s, tick, tick_s)
            if got is None:
                return None
            outcome, ev = got
        return _verdict(outcome, ev, ids)

    return run


def pytest_present(
    command: str, cfg: Config | None, *, timeout_s: float = 0, budget: Budget | None = None
) -> Present:
    """A `Present` over the project's test command: a test id is in the tree when its file and
    name are, and a parametrised case when pytest's own collection lists it (a text search of
    the file cannot tell `[1]` from a `1` elsewhere). Where collection cannot be run the case
    reads as unknown (None): the search then stops undecided rather than blame or excuse a
    change on a guess."""

    def present(tree: Path, ids: list[str]) -> bool | None:
        if any(_asked(tree, i) != i for i in ids):
            return False
        cases = [i for i in ids if "[" in i]
        if not cases:
            return True
        if not _names_pytest(command):
            return None
        files = sorted({i.partition("::")[0] for i in cases})
        narrowed = TS.run_command(command, files, tree)
        if not narrowed:
            return None
        # one -q lists the ids; a second turns the list into per-file counts
        words = [
            w for w in shlex.split(_without_deselect(narrowed))
            if not re.fullmatch(r"-[qv]+|--quiet|--verbose", w)
        ]  # fmt: skip
        narrowed = shlex.join([*words, f"--rootdir={tree}"])
        if budget is not None:
            budget.take()  # a collection is a run of its own
        seen: list[str] = []
        limit = {"timeout_s": max(1, math.ceil(timeout_s))} if timeout_s else {}
        outcome, _ev = G.run_command_gate(
            GateDef(id=GATE_ID, command=f"{narrowed} --collect-only -q -m '' -k ''", **limit),
            tree,
            cfg=cfg if cfg is not None else Config.load(tree),
            keep_output=lambda out: seen.append(out) or "",
        )
        if outcome != "passed":
            return None  # a collection that did not finish proves nothing either way
        listed = {ln.strip() for ln in "".join(seen).splitlines()}
        return all(c in listed for c in cases) if listed else None

    return present
