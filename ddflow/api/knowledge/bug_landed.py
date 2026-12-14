"""Validation for a bug repair named by ``bug fixed --landed <sha>``.

The landing must be on the base and its first parent must provide the unfixed tree. The
regression test runs on both, and where the report has a captured pytest assertion, that
same assertion must fail on the parent: an unrelated red-to-green transition is not proof
of this bug's repair (B-landed-check-wrong-commit).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...infra import worktree as W
from ...services import gates as G
from ...services import reprobundle as RB
from ...services.gates.baseline_red_match import _same_failure
from ...services.testrunner.pytest_runner import _TESTS_FAILED
from .bug_lint import _is_node_id
from .regression import _half_node_id_why


def _landing_for(
    repo: Path, cfg, st, item: str, landed: str, tests: list[str], verify_regression: bool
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
        why := _failure_attribution_why(repo, cfg, st.bugs[item], landing, tests)
    ):
        return None, why
    return landing, ""


def _reported_sha(repo: Path, bug: Any) -> str:
    """The commit the bug's reproduction bundle was collected in, or "" for an old record."""
    bundle = RB.read(repo, bug.repro)
    if not isinstance(bundle, dict):
        return ""
    return str((bundle.get("tree") or {}).get("tree_sha") or "")


def _assertion_at(repo: Path, cfg, sha: str, test: str) -> tuple[bool, str]:
    """Whether pytest ran ``test`` red on ``sha``, and its retained assertion text."""
    status, ev = G.verify_regression_test(repo, cfg, tree=repo, base=sha, after=sha, tests=[test])
    if status != G.REGRESSION_FAILS_ON_FIX or ev.get("fix_exit") != _TESTS_FAILED:
        return False, ""
    text = "\n".join(line for line in ev.get("fix_output_tail", []) if str(line).startswith("E "))
    return True, text


def _failure_attribution_why(
    repo: Path, cfg, bug: Any, landing: tuple[str, str], tests: list[str]
) -> str:
    """Refuse a red-to-green transition that belongs to a different failure.

    File kinds cannot tell a helper repair from an expectation edit. A regression test
    introduced after the report has no captured assertion and keeps the ordinary check.
    """
    reported_sha = _reported_sha(repo, bug)
    if not reported_sha:
        return ""
    after, before = landing
    for test in tests:
        reported_failed, reported = _assertion_at(repo, cfg, reported_sha, test)
        if not reported_failed:
            continue
        candidate_failed, candidate = _assertion_at(repo, cfg, before, test)
        if reported and candidate_failed and candidate and _same_failure(candidate, reported):
            continue
        return (
            f"--landed: {after[:12]} addresses a different failure for {test} than the one "
            f"reported at {reported_sha[:12]}, or its first parent leaves no comparable "
            "assertion. Missing text (for example --tb=no) does not make this a new test. "
            "Name the commit that repaired the reported failure, or use "
            "--skip-regression-verify --verify-reason '<why this attribution was reviewed>'."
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
