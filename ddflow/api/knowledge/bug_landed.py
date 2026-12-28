"""Validation for a bug repair named by ``bug fixed --landed <sha>``.

The landing must be on the base and its first parent must provide the unfixed tree. The
regression test runs on both, and where the report has a captured pytest assertion, that
same assertion must fail on the parent: an unrelated red-to-green transition is not proof
of this bug's repair (B-landed-check-wrong-commit).

Ports and adapters: this API orchestrates the existing ``CI.merge_tree`` worktree boundary,
``services.testrunner`` readers and ``services.gates`` command-execution port. Those reused
layers own filesystem, runner-specific collection and subprocess work; no new adapter is added.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...infra import worktree as W
from ...services import ci as CI
from ...services import gates as G
from ...services import reprobundle as RB
from ...services import testrunner as TR
from ...services import testselect as TS
from ...services.gates.baseline_red_match import _same_failure
from ...services.gates.baseline_sig import failure_sig
from .bug_lint import _is_node_id
from .regression import _half_node_id_why


def _landing_for(
    repo: Path,
    cfg,
    st,
    item: str,
    landed: str,
    tests: list[str],
    verify_regression: bool,
    mutation: dict[str, str] | None = None,
) -> tuple[tuple[str, str] | None, str]:
    """The checked landing pair, or ``(None, why it cannot prove the close)``."""
    if not landed.strip():
        return None, _half_node_id_why(tests) if verify_regression else ""
    landing, why = _landing(repo, cfg, landed)
    if why:
        return None, f"--landed: {why}"
    loose = [t for t in tests if not _is_node_id(t)]
    if verify_regression and loose:
        return None, (
            "--landed checks each test on the commit's first parent and on the commit, which "
            "needs pytest node ids (path/to/test_x.py::test_name) in --regression-test; "
            f"{'; '.join(loose)} could not be checked and would close the bug unverified."
        )
    if verify_regression and (
        why := _failure_attribution_why(repo, cfg, st.bugs[item], landing, tests, mutation=mutation)
    ):
        return None, why
    return landing, ""


def _reported_sha(repo: Path, bug: Any) -> str:
    """The commit the bug's reproduction bundle was collected in, or "" for an old record."""
    bundle = RB.read(repo, bug.repro)
    if not isinstance(bundle, dict):
        return ""
    return str((bundle.get("tree") or {}).get("tree_sha") or "")


@dataclass(frozen=True)
class _Observation:
    """One historical run, distinct from a test that did not exist in that tree."""

    failed: bool = False
    passed: bool = False
    text: str = ""
    complete: bool = False
    unavailable: str = ""


#: pytest's exit when it collected nothing.
_NOTHING_COLLECTED = 5


def _holds_no_test(module: Path, test: str) -> bool:
    """Whether a module in which pytest collected nothing did not hold ``test`` either. A module that skips
    itself collects nothing as well, and pytest does not say so: only one that neither names the test
    (its class or its function) nor speaks of skipping is without it
    (B-landed-new-test-in-empty-module)."""
    text = module.read_text(encoding="utf-8", errors="replace")
    names = [part.split("[", 1)[0] for part in test.split("::")[1:]]
    return "skip" not in text.lower() and not any(
        re.search(rf"\b{re.escape(name)}\b", text) for name in names
    )


def _listing_proves_absent(repo: Path, cfg, command: str, tree: Path, test: str, reader) -> bool:
    """Only a completed collection can settle a parametrized or inherited node: one that lists other
    tests, or one that found the module and no test in it (`_holds_no_test`)."""
    listing = reader.collect_command(command, [reader.file_of(test)], tree)
    if not listing:
        return False
    seen: list[str] = []
    outcome, ev = G.run_command_gate(
        G.GateDef(id="regression_check", title="regression test collection", command=listing),
        tree,
        cfg=cfg,
        code_root=repo,
        keep_output=lambda out: seen.append(out) or "",
    )
    if reader is TR.PYTEST and ev.get("exit") == _NOTHING_COLLECTED:
        return _holds_no_test(tree / reader.file_of(test), test)
    listed = reader.listed_ids("".join(seen)) if outcome == "passed" else set()
    if not listed or test in listed:
        return False
    # A different parametrization (including the former unparametrized id) is exact absence,
    # not an ambiguous parent listing. Non-parametrized child ids stay conservative.
    exact_pytest_case = reader is TR.PYTEST and reader.needs_listing(test)
    return exact_pytest_case or not any(reader.names(test, w) for w in listed)


def _assertion_at(repo: Path, cfg, sha: str, test: str) -> _Observation | None:
    """The whole failure evidence for ``test`` on ``sha``; None when its node is absent.

    Read the runner's full parsed reasons/details, not its short presentation tail. Anything
    missing or deliberately suppressed is NOT silently interpreted as a newly introduced test.
    """
    filename = test.split("::", 1)[0]
    with CI.merge_tree(repo, sha, "") as (tree, why):
        if tree is None:
            return _Observation(unavailable=why)
        if not (tree / filename).is_file():
            return None
        defn = G.load_gates(repo, cfg).get("unit_tests")
        command = TS.run_command(defn.command if defn else "", [test], tree)
        if not command:
            return _Observation(unavailable="no runnable pytest command")
        reader = TR.reader_for(command, cfg)
        needs_collection = reader is TR.PYTEST or reader.needs_listing(test)
        if needs_collection and _listing_proves_absent(repo, cfg, command, tree, test, reader):
            return None  # A completed, non-empty collection proves this node did not exist.
        outcome, ev = G.run_command_gate(
            G.GateDef(id="regression_check", title="regression test", command=command),
            tree,
            cfg=cfg,
            code_root=repo,
        )
    if outcome == "passed":
        return _Observation(passed=True)
    if outcome != "failed":
        reason = ev.get("reason") or f"{test} ran {outcome}, not red, at {sha[:12]}"
        return _Observation(unavailable=reason)
    reason = (ev.get("failed_reasons") or {}).get(test, "")
    details = (ev.get("failed_details") or {}).get(test)
    return _Observation(
        failed=True,
        text=failure_sig(ev, test),
        complete=bool(failure_sig(ev, test)) and ("..." not in reason or bool(details)),
    )


def _failure_attribution_why(
    repo: Path,
    cfg,
    bug: Any,
    landing: tuple[str, str],
    tests: list[str],
    *,
    mutation: dict[str, str] | None = None,
) -> str:
    """Refuse a red-to-green transition that belongs to a different failure.

    File kinds cannot tell a helper repair from an expectation edit. A regression test
    introduced after the report has no captured assertion and keeps the ordinary check.
    The established mutation route covers a flaky test that passes when rerun at filing,
    but never suppresses comparison of a usable reported failure (`regression_testfix`).
    """
    reported_sha = _reported_sha(repo, bug)
    if not reported_sha:
        return ""
    after, before = landing
    for test in tests:
        reported = _assertion_at(repo, cfg, reported_sha, test)
        if reported is None or (reported.passed and mutation):
            continue
        if not reported.failed:
            reason = reported.unavailable or f"{test} did not fail there today"
            return (
                f"--landed: the reported failure at {reported_sha[:12]} cannot be checked "
                f"({reason}); {test} must not be presumed new. Use "
                "--skip-regression-verify --verify-reason '<why this attribution was reviewed>'."
            )
        candidate = _assertion_at(repo, cfg, before, test)
        if (
            reported.complete
            and candidate is not None
            and candidate.complete
            and candidate.failed
            and _same_failure(candidate.text, reported.text)
        ):
            continue
        return (
            f"--landed: {after[:12]} addresses a different failure for {test} than the one "
            f"reported at {reported_sha[:12]}, or leaves incomplete failure evidence. "
            "Suppressed or truncated text does not make this a new test. Name the commit "
            "that repaired the reported failure, or use --skip-regression-verify "
            "--verify-reason '<why this attribution was reviewed>'."
        )
    return ""


def _landed_after(repo: Path, cfg, landed: str, tests: list[str]) -> list[str]:
    """Those of ``tests`` the commit ``landed`` does not hold, which then landed after it (Bebd0a49eab): a
    new case of an old test counts, as does a new test of an old class. A commit that cannot be asked
    holds them all: the ordinary check then says why it cannot run."""
    defn = G.load_gates(repo, cfg).get("unit_tests")
    later = []
    with CI.merge_tree(repo, landed, "") as (tree, _why):
        for test in tests if tree is not None else ():
            command = TS.run_command(defn.command if defn else "", [test], tree)
            reader = TR.reader_for(command, cfg) if command else None
            if not (tree / test.split("::", 1)[0]).is_file() or (
                reader is not None
                and _listing_proves_absent(repo, cfg, command, tree, test, reader)
            ):
                later.append(test)
    return later


def _verify_on_landing(
    repo: Path, cfg, landing: tuple[str, str], tests: list[str], mutation: dict[str, str] | None
) -> tuple[str, dict[str, Any]]:
    """`verify_regression_test` on the landing and its first parent. Each test comes from where it landed:
    one the landing holds, from the landing; a later one, from the base's head. Every one must hold up."""
    after, before = landing
    later = _landed_after(repo, cfg, after, tests)
    head = W.rev(repo, cfg.worktree.base_ref or W.default_branch(repo)) if later else ""
    held = [t for t in tests if t not in later]
    status, ev = "", {}
    for named, tests_from in ((held, ""), (later, head or "")):
        if not named:
            continue
        status, found = G.verify_regression_test(
            repo, cfg, tree=repo, base=before, tests=named, after=after,
            mutation=mutation, tests_from=tests_from,
        )  # fmt: skip
        ev = {**ev, "later_tests": found} if ev else found
        if status not in (G.REGRESSION_VERIFIED, G.VERIFIED_BY_MUTATION):
            return status, found
    return status, ev


def _landing(repo: Path, cfg, ref: str) -> tuple[tuple[str, str] | None, str]:
    """``((sha, its first parent), "")`` or ``(None, why ref cannot be a landing)``."""
    sha = W.rev(repo, ref.strip())
    if not sha:
        return None, f"{ref.strip()!r} names no commit in this repository"
    base = cfg.worktree.base_ref or W.default_branch(repo)
    if not W.git(repo, "merge-base", "--is-ancestor", sha, base).ok:
        return None, f"{sha[:12]} is not on {base!r}: a fix has landed only once it is there"
    parent = W.rev(repo, f"{sha}^1")
    if not parent:
        return None, f"{sha[:12]} has no parent, so there is no source from before the fix"
    return (sha, parent), ""


@dataclass(frozen=True)
class _Path:
    """How ``sha`` came to the base, by git: ``after`` are the base's own commits (first parents) since,
    the oldest first; ``brought``: the first of them brought it (a merge), it is none of them itself."""

    sha: str
    after: tuple[str, ...] = ()
    brought: bool = False


def _way_in(repo: Path, cfg, sha: str) -> _Path:
    """`_Path` of a commit on the base. `GitError` when git cannot say: a close that went on would leave
    whoever needs the fix task waiting, and nothing would look again."""
    base = cfg.worktree.base_ref or W.default_branch(repo)
    got = W.git(
        repo, "rev-list", "--first-parent", "--ancestry-path", "--reverse", f"{sha}..{base}"
    )
    if not got.ok:
        raise W.GitError(f"git could not say how {sha[:12]} came to {base}: {got.err or got.code}")
    after = tuple(got.out.split())
    had = W.git(repo, "merge-base", "--is-ancestor", sha, f"{after[0]}^1") if after else None
    if had is not None and had.code not in (0, 1):
        raise W.GitError(f"git could not say how {sha[:12]} came to {base}: {had.err or had.code}")
    return _Path(sha, after, had is not None and had.code == 1)


def _landing_item(st, way: _Path) -> str:
    """The item whose landing brought ``way.sha`` to the base, by the log: it landed as that commit, as
    the merge that brought it, or as a branch of several commits that was fast-forwarded (the first
    landing after it, on a base that did not have it yet). "" for a commit made on the base, or landed
    by no item the log knows. Git is asked before the events lock, the log under it."""
    landed = {it.merged_sha: it for it in st.live_items() if it.merged_sha}
    for own in (way.sha, *(way.after[:1] if way.brought else ())):
        if own in landed:
            return landed[own].id
    first = next((landed[c] for c in way.after if c in landed), None)
    if way.brought or first is None or not first.landed_before:
        return ""
    return "" if first.landed_before in (way.sha, *way.after) else first.id
