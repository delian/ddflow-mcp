"""The standalone run `[merge].when_main_red = promiscuous` lands by.

D-promiscuous-standalone-proof-2026-12-01. While the working branch is red a change lands only
when its own tests pass on the exact content that would land: the fixed source commit merged
with the fixed target commit, in a throwaway detached worktree (`ci.scratch.merge_tree`).

The tests are the test files the change adds or modifies, the tests the project's selector
(`testselect`, with the `[gates]` bounds but no file budget) finds for each changed code file,
and the always-run guards. Where the covering tests cannot be narrowed (a hub module, test
infrastructure, an unreadable graph) the whole suite runs as well. A failure is tolerated only when
it is already red on the target with the same failure text (the digest of the target's suite
record) and its file is neither a test the change adds or modifies nor one that reaches it by a
changed, declared or import route (D-promiscuous-tolerate-main-red-2026-12-02): for those nobody
can tell whether the change causes the failure. An always-run guard and a pick by a shared name or
phrase are named tests that do not reach the change, so a known red of theirs does not hold.
Anything else holds: a code file no test covers, a command
that no test runner reads, a timeout, a partial result, a run in which no test passed. Could-not-run is
never passed. One change has nothing to run: documents only, with no covering test.

Ports: git and worktrees through `infra.worktree`, selection through `testselect`, the run
through the command-gate runner. No network, agent or provider is involved.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from ..config import Config
from ..core.bookkeeping import is_state
from ..core.globs import match as globs_match
from ..infra import proc as P
from ..infra import worktree as W
from . import baseline_store as BS
from . import changes as CH
from . import ci_scope as CS
from . import flakes as FK
from . import mainwatch as MW
from . import testrunner as TRN
from . import testscope as TSC
from . import testselect as TS
from .ci.scratch import merge_tree
from .ci.types import CONFLICT
from .gates import runner as G
from .gates import suite_shape as SS
from .gates import testcmd as TC
from .gates.defs import GateDef, load_gates

PASSED = "passed"
FAILED = "failed"
UNAVAILABLE = "unavailable"
PARTIAL = "partial"
#: No bounded set of tests could be named for the change, so nothing was run.
UNDETERMINED = "undetermined"
#: Every changed file is a document and no test covers any: nothing to run (operator 2026-12-01).
DOCUMENTS_ONLY = "documents-only"

#: The id the run goes by. Not `unit_tests`: that id is result-cached by a key that leaves
#: documents out, and a proof must run on the content it is about.
GATE_ID = "merge_standalone"
_NO_RUNNER = "no test runner reads the test command (see [test_runner])"
#: Most ids a text line names; the evidence keeps them all.
_SHOWN = 8


def _some(ids: Sequence[str]) -> str:
    more = f" (+{len(ids) - _SHOWN} more)" if len(ids) > _SHOWN else ""
    return ", ".join(ids[:_SHOWN]) + more


@dataclass(frozen=True)
class Proof:
    """What one standalone run established about ``source_sha`` merged with ``target_sha``."""

    source_sha: str
    target_sha: str
    result: str
    why: str = ""
    tree: str = ""
    tests: tuple[str, ...] = ()
    command: str = ""
    failing: tuple[str, ...] = ()
    #: The failing ids that were already failing on the working branch.
    already_red: tuple[str, ...] = ()
    #: Why the whole suite ran too ("" when the covering tests could be named).
    whole_suite: str = ""
    #: Failures, of a named covering run or of the whole suite, already red on the target with the
    #: same failure text, in no test file the change owns or reaches.
    tolerated: tuple[str, ...] = ()
    #: Hub modules the import walk did not pass (`[gates].unit_tests_hub_importers`).
    cut_at: tuple[str, ...] = ()
    counts: str = ""
    log: str = ""

    @property
    def ok(self) -> bool:
        return self.result in (PASSED, DOCUMENTS_ONLY)

    def text(self) -> str:
        out = (
            f"standalone run of {self.source_sha[:12]} merged with {self.target_sha[:12]}"
            + (f" (tree {self.tree[:12]})" if self.tree else "")
            + f": {self.result}"
        )
        if self.why:
            out += f"; {self.why}"
        if self.tests:
            out += f"; tests: {_some(self.tests)}"
        if self.whole_suite:
            out += f"; whole suite run because {self.whole_suite}"
        if self.counts:
            out += f"; {self.counts}"
        if self.failing:
            out += f"; failing: {_some(self.failing)}"
        if self.already_red:
            out += (
                "; already red on the working branch and covering this change, so whether the "
                f"change causes it cannot be told: {_some(self.already_red)}"
            )
        if self.tolerated:
            out += f"; known red, not covering this change, tolerated: {_some(self.tolerated)}"
        return out

    def evidence(self) -> dict[str, Any]:
        return {k: list(v) if isinstance(v, tuple) else v for k, v in asdict(self).items()}


@dataclass(frozen=True)
class _Chosen:
    """The test files to run, or why none can be named (``result`` set)."""

    own: tuple[str, ...] = ()
    covering: tuple[str, ...] = ()
    #: The covering files the change REACHES (changed, declared, one or two imports): a known
    #: red among them is ambiguous and holds. The rest of ``covering`` (always-run guards, weak
    #: picks by a shared string) are named but do not reach the change.
    reach: tuple[str, ...] = ()
    cut_at: tuple[str, ...] = ()
    result: str = ""
    why: str = ""
    unnarrowed: str = ""  #: why the named tests are not enough: run the whole suite too


def _undetermined(why: str) -> _Chosen:
    return _Chosen(result=UNDETERMINED, why=why)


def _covering(
    cfg: Config, tree: Path, base: str, listed: list[str], group: list[str]
) -> TS.Selection | None:
    """What the selector gives for ``group``; a file budget would make the run partial."""
    bounds = {**TSC.limits(cfg), "max_files": 0}
    return TS.select(tree, base, changed=group, listed=listed, **bounds)


def _not_narrowed(group: list[str], sel: TS.Selection) -> str:
    """Why ``sel`` does not name every test of ``group``, or ""."""
    if why := CS._infrastructure(group):
        return why
    named = _some(group)
    if sel.full:
        return f"{named}: {sel.full}"
    if sel.unparsed:
        return f"{named}: the import graph cannot read {_some(sel.unparsed)}"
    return f"{named}: the selection was cut" if sel.cut else ""


def _is_document(cfg: Config, path: str) -> bool:
    """A `[gates].doc_globs` file that is no program and configures no suite: a `.py` file under
    a docs directory is code."""
    if path.endswith(".py") or path.rsplit("/", 1)[-1] in CS.INFRASTRUCTURE:
        return False
    return any(globs_match(path, g) for g in cfg.gates.doc_globs)


def _unknown(changed: list[str] | None, listed: list[str] | None) -> _Chosen | None:
    """Why there is nothing to select for, or None."""
    if changed is None or listed is None:
        return _Chosen(result=UNAVAILABLE, why="git could not say what the merge would change")
    if not changed:
        return _undetermined("no test can be determined: only ddflow records change")
    return None


@dataclass
class _Picked:
    """What the selector named over every group of changed files."""

    tests: set[str] = field(default_factory=set)
    reach: set[str] = field(default_factory=set)
    cut_at: set[str] = field(default_factory=set)
    unnarrowed: list[str] = field(default_factory=list)


def _reach(sel: TS.Selection, tests: set[str]) -> set[str]:
    """The selected test files a route that reaches the change picked (an import, a changed or
    declared test, a reader of the path), and every test file the import graph could not read:
    it may import the change, and unknown reach is not "no reach"."""
    routed = {t.path for t in sel.tests if t.path in tests and t.path in sel.backed}
    return routed | {u for u in sel.unparsed if TS.is_test_file(u)}


def _select_all(
    cfg: Config, tree: Path, base: str, listed: list[str], code: list[str], docs: list[str]
) -> _Picked | _Chosen:
    """One selection per changed code file, so that one covered file never vouches for an
    uncovered one, and one for the documents; a `_Chosen` when the change must be held."""
    picked = _Picked()
    for group, required in [([c], True) for c in code] + ([(docs, False)] if docs else []):
        sel = _covering(cfg, tree, base, listed, group)
        if sel is None:
            return _Chosen(result=UNAVAILABLE, why=f"the selector could not read {_some(group)}")
        tests = {t.path for t in sel.tests if (tree / t.path).is_file()}
        # a document needs no covering test, nor a suffix the selector knows (a picture)
        # an incomplete selection is never "no covering test", for documents neither
        incomplete = sel.full or sel.unparsed or sel.cut
        why = _not_narrowed(group, sel) if required or incomplete else ""
        if why:
            picked.unnarrowed.append(why)
        elif required and not tests:
            return _undetermined(f"no test covers {_some(group)}")
        picked.tests |= tests
        # a route other than a text guess: an import, a changed or declared test, or one that
        # reads the changed file by its path (the reads index)
        picked.reach |= _reach(sel, tests)
        picked.cut_at |= set(sel.cut_at)
    return picked


def _uncovered(changed: list[str], docs: list[str]) -> _Chosen:
    """A change no test reaches: documents have nothing to run (operator 2026-12-01, even where
    an always-run guard is declared); code is held."""
    if len(docs) != len(changed):
        return _undetermined(f"no test covers the change ({_some(changed)})")
    return _Chosen(result=DOCUMENTS_ONLY, why="documents only, nothing to run")


def _choose(cfg: Config, tree: Path, base: str) -> _Chosen:
    """The tests of the change ``base``..HEAD of ``tree``."""
    found = CH.changed_paths(tree, base, include=("committed",))
    changed = None if found is None else [c for c in found if not is_state(c)]
    listed = TS._listed(tree)
    if why := _unknown(changed, listed):
        return why
    own = {c for c in changed if TS.is_test_file(c) and (tree / c).is_file()}
    rest = [c for c in changed if not TS.is_test_file(c)]
    docs = [c for c in rest if _is_document(cfg, c)]
    code = [c for c in rest if c not in docs]
    picked = _select_all(cfg, tree, base, listed, code, docs)
    if isinstance(picked, _Chosen):
        return picked
    guards = set(CS.always_tests(cfg, tree))  # a declared guard covers every change
    if not own and not picked.tests and not picked.unnarrowed:
        return _uncovered(changed, docs)
    covering = (picked.tests | guards) - own
    return _Chosen(
        tuple(sorted(own)),
        tuple(sorted(covering)),
        tuple(sorted(picked.reach - own)),
        tuple(sorted(picked.cut_at)),
        unnarrowed="; ".join(dict.fromkeys(picked.unnarrowed)),
    )


def _ignores_paths(gdef: GateDef, tree: Path, runner: Any) -> bool:
    """Whether the command or the runner's config leaves tests out of the run: such a suite is
    narrowed, and the runner does not count what it ignored."""
    return runner.hides_paths(gdef.command, gdef.env, tree)


def _masked(outcome: str, counts: dict[str, int]) -> bool:
    """A run said to pass whose own summary reports failures: the exit status was masked."""
    return outcome == PASSED and bool(counts.get(FAILED) or counts.get("error"))


def _execute(
    tree: Path, gdef: GateDef, command: str, run: dict[str, Any]
) -> tuple[str, dict[str, Any], str]:
    """``(outcome, evidence, whole output)`` of ``command`` run as the proof's gate."""
    seen: list[str] = []
    keep = run.get("keep_output")

    def capture(out: str) -> str:
        seen.append(out)
        return keep(out) if keep else ""

    # The runner lifts a fail-fast it can; one it cannot lift makes a failed run partial.
    asked_command = command
    lifted = run["runner"].lift_fail_fast(command, gdef.env)
    unlifted = lifted is None and run["runner"].stops_early(command)
    command, env = lifted if lifted is not None else (command, dict(gdef.env))
    outcome, ev = G.run_command_gate(
        replace(gdef, id=GATE_ID, command=command, env=env),
        tree,
        cfg=run["cfg"],
        keep_output=capture,
        on_tick=run.get("tick"),
        tick_s=run.get("tick_s", 0),
    )
    ev = {
        **ev,
        "executed_command": command,
        "asked_command": asked_command,
    }  # what ran, after the lift: it is judged, not the ask
    if unlifted and outcome == FAILED:
        outcome, ev = PARTIAL, {**ev, "reason": "the command stops at its first failure"}
    return outcome, ev, "".join(seen)


def _summary(runner: Any, output: str, ev: dict[str, Any]) -> str:
    """The runner's counts of ``output`` as a line `TC.counts_of` reads back (`3 passed`)."""
    found = runner.counts(output or str(ev.get("tail", "")))
    return ", ".join(f"{n} {k}" for k, n in found.items())


def _stopped(runner: Any, asked: str, ev: dict[str, Any]) -> bool:
    """Whether the run that executed may have stopped at its first failure: the command that RAN
    (after the lift) says so, or the one asked for did explicitly (`-x` stays asked)."""
    return runner.stops_early(str(ev.get("executed_command") or asked)) or runner.stops_explicitly(
        asked
    )


def _said(
    command: str, outcome: str, ev: dict[str, Any], runner: Any, output: str = ""
) -> dict[str, Any]:
    return {
        "result": outcome,
        "why": str(ev.get("reason", "")),
        "command": str(ev.get("executed_command") or command),
        "counts": _summary(runner, output, ev),
        "log": str(ev.get("output_log", "")),
    }


def _tolerated(
    failing: Sequence[str],
    ev: dict[str, Any],
    red: set[str],
    digests: Mapping[str, str],
    held_files: set[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(tolerated, held)`` of the failing ids (D-promiscuous-tolerate-main-red-2026-12-02): a
    failure does not hold when it is red on the target with the same failure text and is in
    none of ``held_files`` (the change's own tests and the ones that reach it). A record with
    no text, or a run with none, compares nothing and does not claim a new failure."""
    reasons = ev.get("failed_reasons") or {}
    ok: list[str] = []
    held: list[str] = []
    for i in failing:
        want, got = digests.get(i, ""), str(reasons.get(i, ""))
        same = i in red and bool(want) and bool(got) and BS.digest_of(got) == want
        reaches = i.split("::", 1)[0] in held_files
        (ok if same and not reaches else held).append(i)
    return tuple(ok), tuple(held)


def _run_named(
    tree: Path,
    gdef: GateDef,
    tests: Sequence[str],
    red: set[str],
    run: dict[str, Any],
    held_files: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run ``tests``; the `Proof` fields of what they said. The marker filter is off: a test
    the project's own filter deselects has not run, and would not be verified. A failure
    that is red on the target with the same text and in none of ``held_files`` is tolerated
    (`_tolerated`); with ``held_files`` None (the change's own tests) every failure holds."""
    runner = run["runner"]
    cmd = runner.narrow(gdef.command, list(tests), tree) if runner else ""
    if not cmd:
        return {"result": UNAVAILABLE, "why": _NO_RUNNER}
    if _ignores_paths(gdef, tree, runner):  # an ignored test file never runs, and nothing counts it
        return {"result": UNAVAILABLE, "why": "the test command is narrowed: it ignores paths"}
    cmd = runner.unfiltered(cmd)
    outcome, ev, output = _execute(tree, gdef, cmd, run)
    failing = tuple(ev.get("failed_tests") or ())
    said = {
        **_said(cmd, outcome, ev, runner, output),
        "failing": failing,
        # a known red covers the change only where the change owns or reaches its file
        "already_red": tuple(
            i
            for i in failing
            if i in red and (held_files is None or i.split("::", 1)[0] in held_files)
        ),
    }
    counts = TC.counts_of(said["counts"])
    masked = _masked(outcome, counts)  # asked of the run itself, before any failure is forgiven
    if outcome == FAILED and held_files is not None:
        said = _forgive(
            said, (ev, output), counts, red, run.get("red_digests") or {}, set(held_files), runner
        )
        outcome = said["result"]
    said = _ran_what_it_should(said, outcome, masked, counts, tests)
    return said


def _ran_what_it_should(
    said: dict[str, Any], outcome: str, masked: bool, counts: dict[str, int], tests: Sequence[str]
) -> dict[str, Any]:
    """``said`` of a run, with a pass taken back when it did not verify what was asked: a masked
    exit status, a deselected or skipped test, or no test that passed."""
    if masked:
        return {
            **said,
            "result": UNAVAILABLE,
            "why": "the exit status disagrees with the failures the summary reports",
        }
    if outcome != PASSED:
        return said
    if counts.get("deselected"):
        return {**said, "result": PARTIAL, "why": f"{counts['deselected']} test(s) were deselected"}
    if not counts.get(PASSED) and not said.get("tolerated"):
        return {**said, "result": UNAVAILABLE, "why": f"no test passed in {_some(tests)}"}
    if counts.get("skipped"):  # a skipped test has not been verified, whether own or covering
        return {**said, "result": PARTIAL, "why": f"{counts['skipped']} test(s) were skipped"}
    return said


def _accounted(
    said: dict[str, Any],
    ev: dict[str, Any],
    rows: set[tuple[str, str]],
    counts: dict[str, int],
    runner: Any,
) -> bool:
    """Whether the failure rows of a FAILED named run account for every failure it counted (a cut
    list, an unreadable count summary or a missing row proves nothing)."""
    named = counts.get(FAILED, 0) + counts.get("error", 0)
    return bool(
        runner.tests_failed(ev)
        and said["failing"]
        and not ev.get("failed_tests_more")
        and named > 0  # a run whose count summary cannot be read accounts for nothing
        and len(rows) >= named
    )


def _split_failures(
    failing: Sequence[str],
    ev: dict[str, Any],
    rows: set[tuple[str, str]],
    red: set[str],
    digests: Mapping[str, str],
    held_files: set[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(tolerated, held)``: `_tolerated`, and a test that both fails and errors is held (the
    target's record keeps one failure text per test, so a second row cannot be shown the same)."""
    tolerated, held = _tolerated(failing, ev, red, digests, held_files)
    twice = {i for i, _ in rows if sum(1 for j, _ in rows if j == i) > 1}
    return (
        tuple(i for i in tolerated if i not in twice),
        (*held, *(i for i in failing if i in twice and i not in held)),
    )


def _forgive(
    said: dict[str, Any],
    run_said: tuple[dict[str, Any], str],
    counts: dict[str, int],
    red: set[str],
    digests: Mapping[str, str],
    held_files: set[str],
    runner: Any,
) -> dict[str, Any]:
    """``said`` of a FAILED named run, made a pass when every failure is tolerated and every
    failure is named (a cut or unparsed list proves nothing)."""
    ev, output = run_said
    rows = {(f["id"], f["kind"]) for f in FK.failed_tests(output)}  # a test may fail AND error
    if not _accounted(said, ev, rows, counts, runner):
        return said
    if runner.stops_early(str(said.get("command", ""))) or runner.stops_explicitly(
        str(ev.get("asked_command", ""))
    ):
        # tests after the first failure may never have run: the covering ones included
        return {**said, "result": PARTIAL, "why": "the command stops at its first failure"}
    tolerated, held = _split_failures(tuple(said["failing"]), ev, rows, red, digests, held_files)
    if held:
        reaches = tuple(i for i in held if i in red and i.split("::", 1)[0] in held_files)
        return {**said, "failing": held, "already_red": reaches}
    return {
        **said,
        "result": PASSED,
        "why": "",
        "failing": (),
        "already_red": (),
        "tolerated": tolerated,
    }


def _judge_failures(
    said: dict[str, Any],
    ev: dict[str, Any],
    output: str,
    named_tests: Sequence[str],
    red: set[str],
    digests: Mapping[str, str] | None,
    runner: Any,
) -> dict[str, Any]:
    """The verdict on a whole suite that FAILED: only failures already red on the target with
    the same text, and in no test file the change owns or reaches (``named_tests``), are
    tolerated."""
    counts = TC.counts_of(said["counts"])
    rows = {(f["id"], f["kind"]) for f in FK.failed_tests(output)}
    ids = tuple(sorted({i for i, _ in rows}))
    named = counts.get(FAILED, 0) + counts.get("error", 0)
    if not runner.tests_failed(ev) or not ids or not named or len(rows) < named:
        return {**said, "why": "not every failure of the suite can be named", "failing": ids}
    if new := tuple(i for i in ids if i not in red):
        return {**said, "failing": new}
    tolerated, held = _split_failures(ids, ev, rows, red, digests or {}, set(named_tests))
    if held:  # only a known red the change owns or reaches is said to cover it
        reaches = tuple(i for i in held if i.split("::", 1)[0] in named_tests)
        return {**said, "failing": held, "already_red": reaches}
    return {**said, "result": PASSED, "why": "", "tolerated": tolerated}


def _run_suite(
    tree: Path, gdef: GateDef, named_tests: Sequence[str], red: set[str], run: dict[str, Any]
) -> dict[str, Any]:
    """Run the whole suite; it passes when every failure is one already red on the target and
    outside ``named_tests``. A run that did not finish, or whose failures cannot all be named,
    is no pass."""
    runner = run["runner"]
    if runner is None:
        return {"result": UNAVAILABLE, "why": _NO_RUNNER}
    if not SS._runs_whole_suite(replace(gdef, id=GATE_ID)) or _ignores_paths(gdef, tree, runner):
        return {
            "result": UNAVAILABLE,
            "why": "the test command is narrowed to test files, not a whole suite",
        }
    outcome, ev, output = _execute(tree, gdef, gdef.command, run)
    said = _said(gdef.command, outcome, ev, runner, output)
    counts = TC.counts_of(said["counts"])
    if _masked(outcome, counts):
        return {
            **said,
            "result": UNAVAILABLE,
            "why": "the exit status disagrees with the failures the summary reports",
        }
    if outcome in (PASSED, FAILED) and counts.get("deselected"):
        return {**said, "result": PARTIAL, "why": f"{counts['deselected']} test(s) were deselected"}
    if outcome == FAILED and _stopped(runner, gdef.command, ev):
        return {**said, "result": PARTIAL, "why": "the suite stops at its first failure"}
    if outcome == FAILED:
        said = _judge_failures(said, ev, output, named_tests, red, run.get("red_digests"), runner)
    if said["result"] == PASSED and not counts.get(PASSED):
        said.update(result=UNAVAILABLE, why="no test passed in the suite")
    return said


def _run(
    tree: Path, gdef: GateDef, chosen: _Chosen, red: set[str], run: dict[str, Any]
) -> dict[str, Any]:
    """The change's own tests, then the covering ones, then -- where they cannot be narrowed --
    the whole suite. The first that is not a pass is the answer."""
    said: dict[str, Any] = {"tests": tuple(sorted({*chosen.own, *chosen.covering}))}
    commands: list[str] = []
    steps = [
        lambda: _run_named(tree, gdef, chosen.own, red, run) if chosen.own else None,
        lambda: (
            _run_named(tree, gdef, chosen.covering, red, run, (*chosen.own, *chosen.reach))
            if chosen.covering
            else None
        ),
        lambda: (
            _run_suite(tree, gdef, (*chosen.own, *chosen.reach), red, run)
            if chosen.unnarrowed
            else None
        ),
    ]
    passes = ran = 0
    for step in steps:
        got = step()
        if got is None:
            continue
        ran += 1
        passes += TC.counts_of(str(got.get("counts", ""))).get(PASSED, 0)  # any step, suite too
        if got.get("command"):
            commands.append(got["command"])
            if step is steps[2]:
                said["whole_suite"] = chosen.unnarrowed  # said only once a suite was started
        forgiven = tuple(dict.fromkeys((*said.get("tolerated", ()), *got.get("tolerated", ()))))
        said.update(got, command=" && ".join(commands))
        if forgiven:  # every step's forgiven failures stay in the evidence, in order
            said["tolerated"] = forgiven
        if said["result"] != PASSED:
            break
    if said.get("result") == PASSED and ran and not passes:
        # a tolerated red verifies nothing of the change: some test of it must have passed
        said.update(result=UNAVAILABLE, why=f"no test passed in {_some(said['tests'])}")
    return said


def prove(
    repo: Path,
    cfg: Config,
    *,
    source_sha: str,
    target_sha: str,
    red_ids: Sequence[str] = (),
    red_digests: Mapping[str, str] | None = None,
    keep_output: Callable[[str], str] | None = None,
    tick: Callable[[], None] | None = None,
    tick_s: float = 0,
) -> Proof:
    """Run the change's tests on ``source_sha`` merged with ``target_sha``."""
    base = Proof(source_sha, target_sha, UNAVAILABLE)
    gdef = load_gates(repo, cfg).get(MW.UNIT_TESTS)
    try:
        with merge_tree(repo, source_sha, target_sha) as (tree, failure):
            if tree is None:
                conflict = getattr(failure, "kind", "") == CONFLICT
                return replace(base, result=FAILED if conflict else UNAVAILABLE, why=str(failure))
            found = W.git(tree, "rev-parse", "HEAD^{tree}")
            chosen = _choose(cfg, tree, target_sha)
            base = replace(base, tree=found.out if found.ok else "", cut_at=chosen.cut_at)
            if chosen.result:
                return replace(base, result=chosen.result, why=chosen.why)
            if gdef is None or not gdef.is_command_gate:
                return replace(
                    base, why="[gate.unit_tests].command is not set, so no test can be run"
                )
            runner = TRN.resolve(gdef.command, cfg, tree)
            if runner is not None and not runner.appendable(gdef.command):
                return replace(
                    base,
                    why=(
                        "the test command cannot be shown to hand an appended option to its runner "
                        "(several commands, a shell wrapper, an open end or a launcher that may "
                        "keep it): no run of it can be shown complete"
                    ),
                )
            run = {
                "cfg": cfg,
                "runner": runner,
                "keep_output": keep_output,
                "tick": tick,
                "tick_s": tick_s,
                "red_digests": dict(red_digests or {}),
            }
            said = _run(tree, gdef, chosen, set(red_ids), run)
    # A run that broke is a run that did not happen: hold, and say why.
    except (OSError, ValueError, RuntimeError, P.TimeoutExpired) as exc:
        return replace(base, why=f"the standalone run broke ({type(exc).__name__}: {exc})"[:600])
    return replace(base, **said)


@dataclass(frozen=True)
class Judgement:
    refusal: str = ""
    evidence: str = ""
    proof: Proof | None = None


def _needs_proof(cfg: Config, state: MW.MainState, item: str) -> bool:
    return cfg.merge.when_main_red == "promiscuous" and state.red and not MW.fixes_main(state, item)


def judge(
    repo: Path,
    cfg: Config,
    st: Any,
    item: str,
    *,
    branch: str,
    source_sha: str = "",
    **run: Any,
) -> Judgement:
    """What `[merge].when_main_red` says about landing ``source_sha`` of ``item`` on
    ``branch``. The run happens only when it decides: promiscuous, red, not the red's fix."""
    state = MW.current(repo, cfg, st, branch=branch)
    proof = None
    if source_sha and _needs_proof(cfg, state, item):
        proof = prove(
            repo,
            cfg,
            source_sha=source_sha,
            target_sha=state.head,
            red_ids=state.failing,
            red_digests=MW.red_digests(repo, cfg, state),
            **run,
        )
    refusal, evidence = MW.merge_verdict(cfg, state, item, proof=proof)
    return Judgement(refusal, evidence, proof)


def forge_merge_hold(
    repo: Path,
    cfg: Config,
    st: Any,
    item: str,
    *,
    base: str,
    head_sha: str,
    tip: Callable[[], str],
    queued: Callable[[], bool | None],
    deferred: bool = False,
    **run: Any,
) -> tuple[str, Proof | None]:
    """``(why ddflow may not ask the forge to merge ``head_sha`` now, the run)``; ``""`` when it
    may. For the merges ddflow starts itself; a person's merge on the forge is theirs. ``tip``
    reads the forge's current tip of ``base``: it is read before and after the run, and one that
    cannot be read holds (nothing says the base is not red). ``deferred``: the forge would
    merge later (auto-merge), so on a red base no run can stand for what it will land on.
    ``hold`` and ``promiscuous`` gate here -- warn and allow keep deciding at `ddflow merge`."""
    if cfg.merge.when_main_red not in ("hold", "promiscuous"):
        return "", None
    before = tip()
    mode = f"([merge].when_main_red = {cfg.merge.when_main_red})"
    remote = MW.current(repo, cfg, st, branch=before) if before else None
    if remote is None or not remote.head:  # the local base never stands in for it
        return (
            f"the tip of {base} on the remote cannot be read, so whether it is red and what "
            f"the merge would land are unknown {mode}"
        ), None
    state = remote if remote.red else MW.current(repo, cfg, st, branch=base)
    if not state.red or MW.fixes_main(state, item):
        return "", None
    state = replace(state, branch=base)
    if cfg.merge.when_main_red == "hold":
        return MW.merge_verdict(cfg, state, item)[0], None
    if deferred:
        return (
            f"{base} is red and an auto-merge happens later, onto a base no run has seen; a "
            f"person merges it, or run `ddflow merge` again once {base} is green {mode}"
        ), None
    if (asked := queued()) is not False:  # a queue lands it later, on a base no run has seen
        return (
            f"{base} is red and its merges go through a merge queue, which would land the "
            f"head later on a newer base {mode}"
            if asked
            else f"{base} is red and whether it has a merge queue cannot be asked {mode}"
        ), None
    # Only what is red on the tip that would be landed on may fail: the local base's reds are not.
    proof = prove(
        repo,
        cfg,
        source_sha=head_sha,
        target_sha=before,
        red_ids=remote.failing,
        red_digests=MW.red_digests(repo, cfg, remote),
        **run,
    )
    refusal = MW.merge_verdict(cfg, state, item, proof=proof)[0]
    if not refusal and tip() != before:
        refusal = (
            f"{base} moved during the standalone run of {head_sha[:12]}; it is run again at the "
            f"next sync {mode}"
        )
    return refusal, proof
