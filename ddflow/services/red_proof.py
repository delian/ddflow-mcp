"""The standalone run `[merge].when_main_red = promiscuous` lands by.

D-promiscuous-standalone-proof-2026-12-01. While the working branch is red a change lands only
when its own tests pass on the exact content that would land: the fixed source commit merged
with the fixed target commit, in a throwaway detached worktree (`ci.scratch.merge_tree`).

The tests are the test files the change adds or modifies, the tests the project's selector
(`testselect`, with the `[gates]` bounds but no file budget) finds for each changed code file,
and the always-run guards. Anything that cannot be determined or run holds: a code file no test
covers, a selection only the whole suite could answer, a command that is not pytest, a timeout, a
partial result, a run in which no test passed. Could-not-run is never passed.

Ports: git and worktrees through `infra.worktree`, selection through `testselect`, the run
through the command-gate runner. No network, agent or provider is involved.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from ..config import Config
from ..core.bookkeeping import is_state
from ..core.globs import match as globs_match
from ..infra import proc as P
from ..infra import worktree as W
from . import changes as CH
from . import ci_scope as CS
from . import mainwatch as MW
from . import testscope as TSC
from . import testselect as TS
from .ci.scratch import merge_tree
from .ci.types import CONFLICT
from .gates import runner as G
from .gates import testcmd as TC
from .gates.defs import GateDef, load_gates

PASSED = "passed"
FAILED = "failed"
UNAVAILABLE = "unavailable"
PARTIAL = "partial"
#: No bounded set of tests could be named for the change, so nothing was run.
UNDETERMINED = "undetermined"

#: The id the run goes by. Not `unit_tests`: that id is result-cached by a key that leaves
#: documents out, and a proof must run on the content it is about.
GATE_ID = "merge_standalone"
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
    #: Hub modules the import walk did not pass (`[gates].unit_tests_hub_importers`).
    cut_at: tuple[str, ...] = ()
    counts: str = ""
    log: str = ""

    @property
    def ok(self) -> bool:
        return self.result == PASSED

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
        if self.counts:
            out += f"; {self.counts}"
        if self.failing:
            out += f"; failing: {_some(self.failing)}"
        if self.already_red:
            out += "; already red on the working branch and covering this change: " + _some(
                self.already_red
            )
        return out

    def evidence(self) -> dict[str, Any]:
        return {k: list(v) if isinstance(v, tuple) else v for k, v in asdict(self).items()}


@dataclass(frozen=True)
class _Chosen:
    """The test files to run, or why none can be named (``result`` set)."""

    own: tuple[str, ...] = ()
    covering: tuple[str, ...] = ()
    cut_at: tuple[str, ...] = ()
    result: str = ""
    why: str = ""


def _undetermined(why: str) -> _Chosen:
    return _Chosen(result=UNDETERMINED, why=why)


def _covering(
    cfg: Config, tree: Path, base: str, listed: list[str], group: list[str], required: bool
) -> tuple[set[str], set[str], _Chosen | None]:
    """``(tests, hubs not passed, why not)`` the selector gives for ``group``."""
    bounds = {**TSC.limits(cfg), "max_files": 0}  # a budget cut would make the run partial
    sel = TS.select(tree, base, changed=group, listed=listed, **bounds)
    named = _some(group)
    why = None
    tests: set[str] = set()
    cut_at: set[str] = set()
    if sel is None:
        why = _Chosen(result=UNAVAILABLE, why=f"the selector could not read {named}")
    elif sel.full:
        why = _undetermined(f"no bounded set of tests covers {named}: {sel.full}")
    elif sel.unparsed:
        why = _undetermined(f"coverage of {named} is unknown: unread {_some(sel.unparsed)}")
    elif sel.cut:
        why = _Chosen(result=PARTIAL, why=f"the selection for {named} was cut")
    else:
        tests = {t.path for t in sel.tests if (tree / t.path).is_file()}
        cut_at = set(sel.cut_at)
        if required and not tests:
            why = _undetermined(f"no test covers {named}")
    return tests, cut_at, why


def _unbounded(changed: list[str] | None, listed: list[str] | None) -> _Chosen | None:
    """Why the change as a whole cannot be selected for, or None."""
    if changed is None or listed is None:
        return _Chosen(result=UNAVAILABLE, why="git could not say what the merge would change")
    if not changed:
        return _undetermined("no test can be determined: only ddflow records change")
    if why := CS._infrastructure(changed):
        return _undetermined(f"no test can be determined: {why}")
    return None


def _choose(cfg: Config, tree: Path, base: str) -> _Chosen:
    """The tests of the change ``base``..HEAD of ``tree``, one selection per changed code file
    so that one covered file never vouches for an uncovered one."""
    found_paths = CH.changed_paths(tree, base, include=("committed",))
    changed = None if found_paths is None else [c for c in found_paths if not is_state(c)]
    listed = TS._listed(tree)
    if why := _unbounded(changed, listed):
        return why
    own = {c for c in changed if TS.is_test_file(c) and (tree / c).is_file()}
    rest = [c for c in changed if not TS.is_test_file(c)]
    docs = [c for c in rest if any(globs_match(c, g) for g in cfg.gates.doc_globs)]
    groups = [([c], True) for c in rest if c not in docs] + ([(docs, False)] if docs else [])
    found: set[str] = set()
    cut_at: set[str] = set()
    for group, required in groups:
        tests, hubs, refused = _covering(cfg, tree, base, listed, group, required)
        if refused is not None:
            return refused
        found |= tests
        cut_at |= hubs
    if not own and not found:
        return _undetermined(f"no test covers the change ({_some(changed)})")
    covering = (found | set(CS.always_tests(cfg, tree))) - own
    return _Chosen(tuple(sorted(own)), tuple(sorted(covering)), tuple(sorted(cut_at)))


def _run(
    cfg: Config,
    tree: Path,
    gdef: GateDef,
    chosen: _Chosen,
    *,
    keep_output: Callable[[str], str] | None,
    tick: Callable[[], None] | None,
    tick_s: float,
) -> dict[str, Any]:
    """The change's own tests, then the covering ones; the `Proof` fields of what they said.
    The change's own tests run with the marker filter off: a deselected one is not verified."""
    said: dict[str, Any] = {"result": PASSED, "why": "", "command": "", "counts": ""}
    commands: list[str] = []
    counts: list[str] = []
    for files, every_marker in ((chosen.own, True), (chosen.covering, False)):
        if not files:
            continue
        cmd = TS.run_command(gdef.command, list(files), tree)
        if not cmd:
            return {**said, "result": UNAVAILABLE, "why": "the test command does not run pytest"}
        if every_marker:
            cmd += " -m ''"
        outcome, ev = G.run_command_gate(
            replace(gdef, id=GATE_ID, command=cmd),
            tree,
            cfg=cfg,
            keep_output=keep_output,
            on_tick=tick,
            tick_s=tick_s,
        )
        commands.append(cmd)
        line = TC.last_count_line(str(ev.get("tail", "")))
        counts.append(line)
        said.update(
            command=" && ".join(commands),
            counts=" / ".join(c for c in counts if c),
            log=str(ev.get("output_log", "")),
        )
        if outcome != PASSED:
            return {
                **said,
                "result": outcome,
                "why": str(ev.get("reason", "")),
                "failing": tuple(ev.get("failed_tests") or ()),
            }
        if not TC.counts_of(line).get(PASSED):
            return {**said, "result": UNAVAILABLE, "why": f"no test passed in {_some(files)}"}
    return said


def prove(
    repo: Path,
    cfg: Config,
    *,
    source_sha: str,
    target_sha: str,
    red_ids: Sequence[str] = (),
    keep_output: Callable[[str], str] | None = None,
    tick: Callable[[], None] | None = None,
    tick_s: float = 0,
) -> Proof:
    """Run the change's tests on ``source_sha`` merged with ``target_sha``."""
    base = Proof(source_sha, target_sha, UNAVAILABLE)
    gdef = load_gates(repo, cfg).get(MW.UNIT_TESTS)
    if gdef is None or not gdef.is_command_gate:
        return replace(base, why="[gate.unit_tests].command is not set, so no test can be run")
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
            said = _run(cfg, tree, gdef, chosen, keep_output=keep_output, tick=tick, tick_s=tick_s)
    # A run that broke is a run that did not happen: hold, and say why.
    except (OSError, ValueError, RuntimeError, P.TimeoutExpired) as exc:
        return replace(base, why=f"the standalone run broke ({type(exc).__name__}: {exc})"[:600])
    red = set(red_ids)
    return replace(
        base,
        tests=tuple(sorted({*chosen.own, *chosen.covering})),
        already_red=tuple(i for i in said.get("failing", ()) if i in red),
        **said,
    )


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
    **run: Any,
) -> tuple[str, Proof | None]:
    """``(why ddflow may not ask the forge to merge ``head_sha`` now, the run)``; ``""`` when it
    may. For the merges ddflow starts itself; a person's merge on the forge is theirs. ``tip``
    reads the forge's current tip of ``base``: it is read before and after the run. Only
    promiscuous gates here -- hold, warn and allow keep deciding at `ddflow merge`."""
    if cfg.merge.when_main_red != "promiscuous":
        return "", None
    before = tip()
    states = [MW.current(repo, cfg, st, branch=ref) for ref in (before, base) if ref]
    if not any(s.head for s in states):
        return MW.merge_verdict(cfg, states[-1], item)[0], None
    state = next((s for s in states if s.red), None)
    if state is None or MW.fixes_main(state, item):
        return "", None
    if not before:
        return (
            f"{base} is red and its tip on the remote cannot be read, so what the merge would "
            "land is unknown ([merge].when_main_red = promiscuous)"
        ), None
    state = replace(state, branch=base)
    proof = prove(repo, cfg, source_sha=head_sha, target_sha=before, red_ids=state.failing, **run)
    refusal = MW.merge_verdict(cfg, state, item, proof=proof)[0]
    if not refusal and tip() != before:
        refusal = (
            f"{base} moved during the standalone run of {head_sha[:12]}; it is run again at the "
            "next sync ([merge].when_main_red = promiscuous)"
        )
    return refusal, proof
