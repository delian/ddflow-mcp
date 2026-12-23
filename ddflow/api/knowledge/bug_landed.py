"""Validation for a bug repair named by ``bug fixed --landed <sha>``.

The landing must be on the base and its first parent must provide the unfixed tree. The
regression test runs on both, and where the report has a captured pytest assertion, that
same assertion must fail on the parent: an unrelated red-to-green transition is not proof
of this bug's repair (B-landed-check-wrong-commit).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...infra import worktree as W
from ...services import ci as CI
from ...services import gates as G
from ...services import reprobundle as RB
from ...services import testrunner as TR
from ...services import testselect as TS
from ...services.ci.member_probe import command_present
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


def _listing_proves_absent(repo: Path, cfg, command: str, tree: Path, test: str, reader) -> bool:
    """Only a completed, non-empty collection can settle a parametrized or inherited node."""
    listing = reader.collect_command(command, [reader.file_of(test)], tree)
    if not listing:
        return False
    seen: list[str] = []
    outcome, _ = G.run_command_gate(
        G.GateDef(id="regression_collection", title="regression test collection", command=listing),
        tree,
        cfg=cfg,
        code_root=repo,
        keep_output=lambda out: seen.append(out) or "",
    )
    listed = reader.listed_ids("".join(seen)) if outcome == "passed" else set()
    if not listed or test in listed:
        return False
    # A different parametrization (including the former unparametrized id) is exact absence,
    # not an ambiguous parent listing. Non-parametrized child ids stay conservative.
    exact_pytest_case = reader is TR.PYTEST and reader.needs_listing(test)
    return exact_pytest_case or not any(reader.names(test, w) for w in listed)


def _run_proves_absent(repo: Path, cfg, command: str, tree: Path, test: str, reader, ev) -> bool:
    """A pytest not-found/no-tests result is absence only when exact collection agrees."""
    pytest_missed = reader is TR.PYTEST and (
        reader.not_found(ev) or reader.ran_nothing(str(ev.get("tail", "")))
    )
    return pytest_missed and _listing_proves_absent(repo, cfg, command, tree, test, reader)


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
        if reader.needs_listing(test):
            if _listing_proves_absent(repo, cfg, command, tree, test, reader):
                return None  # This exact parametrized regression case did not exist.
        elif command_present(command, cfg)(tree, [test]) is False:
            scoped = test.partition("::")[2].split("[", 1)[0]
            inheritance_ambiguous = "::" in scoped and reader.locate(tree, test) != test
            if not inheritance_ambiguous or _listing_proves_absent(
                repo, cfg, command, tree, test, reader
            ):
                return None  # The module existed; this regression node did not.
        outcome, ev = G.run_command_gate(
            G.GateDef(id="regression_check", title="regression test", command=command),
            tree,
            cfg=cfg,
            code_root=repo,
        )
        if _run_proves_absent(repo, cfg, command, tree, test, reader, ev):
            return None  # Static text matched, but exact collection found no such node.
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
