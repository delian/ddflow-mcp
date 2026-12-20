"""The repo-wide guards a selected `ddflow ci run` must always run (B7d4ab0b268): each broke main
past a selection that never reached it (a new tool parameter, a knob read through getattr, a knob
the upgrade manifest does not declare)."""

from __future__ import annotations

import re
from pathlib import Path

from ddflow.config import Config
from ddflow.services import ci_scope
from ddflow.services.ci import tree_guards

ROOT = Path(__file__).resolve().parents[1]

GUARDS = (
    "tests/test_declared_export.py",
    "tests/test_ratchet_no_dead_knobs.py",
    "tests/compat/test_surface.py",
    "tests/test_registry.py",  # hand-rolled register() idioms
    "tests/test_no_agent_literals.py",  # hard-coded agent names
    "tests/test_agent_literals_substring.py",  # Bfb868eef96: agent names inside longer strings
    "tests/test_ci_always_guards.py",  # this file: deleting a flag must be caught too
    "tests/test_driver_copies_agree.py",  # B3acfabb8d4: a driver copy edited alone broke main
    "tests/test_wire_shape_rows_always.py",  # B733a792c10: a tool without its wire-shape row broke main
    "tests/test_mcp_aliases.py",  # B733a792c10: a new tool without its golden alias row broke main
    "tests/test_mcp_families.py",  # B733a792c10: same family table
    "tests/test_pin_recipes_shared_globs.py",  # Bbc580261fb: a recipe file outside shared_globs turns the standing pins rule off
    "tests/test_readme_split.py",  # B733a792c10: the front door's line limit (default always_tests glob)
    "tests/test_verify_docs.py",  # 2026-11-21: a driver doc edited without its packaged copy
    "tests/test_tier_hint.py",  # 2026-11-21: the same edit, the advisory text
    "tests/test_session_start_budget.py",  # the session-start token ceiling
    "tests/test_lease_guard.py",  # Bc2e84ec92f: the lease-API scan
    "tests/test_source_scans.py",  # Bc2e84ec92f: scans moved out of files too dear to run always
)


def test_the_selection_always_runs_these_guards():
    ran = ci_scope.always_tests(Config(), ROOT)
    for guard in GUARDS:
        assert guard in ran, guard


ALWAYS = True


# Bf3cadcc85c: a guard that reads the package SOURCE (a call-site table, a ratchet over every
# module) is reached by no import, so a selected run never held it and `unit_tests` inherited "every
# test this change reaches ran" while main went red (GR-identity added a site to a table that
# test_approvals_sites guards). Such a file declares `ALWAYS = True`.
_ROOT = r"(?:\b(?:PKG|PACKAGE|ROOT)|Path\((?:PKG|PACKAGE|ROOT)\)|\(\w+ / \"ddflow\"\))"
# Bc2e84ec92f: ANY receiver. The first form matched only a root named PKG/PACKAGE/ROOT, so a scan
# through `root` or `pkg` (the lease-API guard) was in no tier and main went red four times.
SCANS_THE_PACKAGE = re.compile(
    r"\.rglob\(\s*[\"'][^\"'\n]*\*[^\"'\n]*\.py[\"']|\.glob\(\s*[\"']\*\*/[^\"'\n]*\*[^\"'\n]*\.py[\"']"
    rf"|\bos\.walk\(\s*{_ROOT}|\b_pkg_py_files\("  # log_cache_support's package walk
)

#: scanners that stay out of the always set, each with its reason
EXEMPT = {
    "tests/test_remedy_texts.py": "two tests of about 2 minutes each: too dear to run on every item",
    "tests/test_testscope_reads.py": "indexes tests/ to check the reads selector on past incidents; over a minute",
}


def _scanners() -> list[str]:
    tests = ROOT / "tests"
    return sorted(
        p.relative_to(ROOT).as_posix()
        for p in tests.rglob("test_*.py")
        if SCANS_THE_PACKAGE.search(p.read_text(encoding="utf-8"))
    )


def test_every_test_that_scans_the_package_source_always_runs():
    # a tree guard runs in every selected ci too, in a stage of its own
    ran = set(ci_scope.always_tests(Config(), ROOT)) | set(tree_guards.files(Config(), ROOT))
    missing = [t for t in _scanners() if t not in ran and t not in EXEMPT]
    assert not missing, (
        f"these tests read the whole package source, so no import closure reaches them: add "
        f"`ALWAYS = True` at module level (or list them in EXEMPT with a reason): {missing}"
    )


def test_the_site_table_guards_are_named_and_always_run():
    ran = set(ci_scope.always_tests(Config(), ROOT))
    for guard in SITE_GUARDS:
        assert guard in ran, guard


#: guards that read the source through a variable root (the regex above cannot see them)
SITE_GUARDS = (
    "tests/test_approvals_sites.py",
    "tests/test_digest_sites.py",
    "tests/test_adapters_clock_env.py",
    "tests/test_adapter_http_guard.py",
    "tests/test_fsio_writers.py",
    "tests/test_gate_evidence_once.py",
)


def test_the_guard_tier_holds_every_declared_guard_for_every_selected_ci():
    """GM-guard-tier: the tier a selected `ddflow ci run` takes is the declared guards plus the cheap
    contract tests that joined by themselves; under the default budget a declared guard is never dropped."""
    from ddflow.services.ci import guards as GD

    got = {g.path for g in GD.tier(Config(), ROOT).guards}
    # a tree guard runs in its own stage, so it is held outside the tier (B-guard-tier-budget-1331)
    assert set(GUARDS) - set(tree_guards.files(Config(), ROOT)) <= got
