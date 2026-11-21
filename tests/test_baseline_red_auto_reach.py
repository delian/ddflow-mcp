"""A measured baseline-red partial is accepted without a person: the reach and always-run guard cases
(split out of `test_baseline_red_auto.py`, r-small-files)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_gate_baseline_red import ID

from ddflow.services.gates import baseline as BL
from ddflow.services.gates import baseline_red as BR


def test_a_ci_whose_always_run_guards_never_ran_is_not_baseline_red(repo, monkeypatch) -> None:
    """B47a1dbeba0: every selected failure is baseline-red, but the always-run guards never ran
    (the selection failed first, so they were skipped). That is NOT baseline-red: a regression
    in a guard is exactly what they exist to catch, and they were never checked."""
    from ddflow.api import gate_baseline as GB

    monkeypatch.setattr(GB, "_ci_ids", lambda *a: [ID])
    monkeypatch.setattr(GB, "_unit_tests_def", lambda *a: SimpleNamespace(command="pytest"))
    monkeypatch.setattr(
        BR,
        "on_base",
        lambda *a: {"red": True, "still_failing": [ID], "base": "main", "base_sha": "a" * 40},
    )
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_cache_ttl_s=0, baseline_red_auto="on"))
    ev: dict = {
        "ci_scope": {
            "scope": "selected",
            "always": 22,
            "always_tests": ["tests/test_guard_a.py", "tests/test_guard_b.py"],
            "ran": {"hooks": True, "selected": False},
        }
    }
    it = SimpleNamespace(id="T1", base="main")
    gdef = SimpleNamespace(command="ddflow ci run")
    outcome, why = GB.apply(repo, cfg, "a", it, "ci", gdef, "failed", ev, None, False)
    assert outcome == "failed", (outcome, why)
    assert "always-run guards" in why
    assert "22 guard file(s)" in why
    assert "tests/test_guard_a.py" in why
    assert outcome != "partial"


def test_an_always_run_guard_reached_by_import_does_not_block_auto_accept(
    repo, monkeypatch
) -> None:
    """B-baseline-red-reach-counts-whole-tree-guards: an always-run guard (`[ci].always_tests`)
    runs for every item, so a change that reaches it by import reaches it trivially -- the reach
    carries no signal that this change caused the failure. When the guard is red on the base
    with the same message (so `red` holds), it must not block auto-accept."""
    from ddflow.services.testselect import Selected, Selection

    guard = "tests/test_always_guard.py"
    (repo / "tests").mkdir(exist_ok=True)
    (repo / guard).write_text("def test_pins():\n    pass\n")
    sel = Selection(
        base="main",
        changed=["ddflow/api/family_schema.py"],
        tests=[Selected(guard, "imports ddflow.api.family_schema", 2)],
    )
    monkeypatch.setattr(BL.TS, "select", lambda tree, base, **kw: sel)
    cfg = SimpleNamespace(
        gates=SimpleNamespace(baseline_red_auto="on"),
        ci=SimpleNamespace(always_tests=[guard]),
    )
    fid = f"{guard}::test_pins"
    auto = BL.auto_decision(cfg, repo, "main", [fid], {"red": True}, {})
    assert auto["accepted"] is True, auto


def test_a_whole_tree_guard_reached_by_import_does_not_block_auto_accept(repo, monkeypatch) -> None:
    """B6450ce772f: an architecture guard (`tests/test_architecture_guards.py`) declares
    ``GOVERNS = ("ddflow/**", ...)`` but imports ddflow modules, so testselect records it with
    the import reason ("imports ..."), not "governs ...". The reach is trivial (it governs the
    whole tree), so when it is red on the base with the same message (`red` holds), it must not
    block auto-accept -- the recorded selection reason must not decide it."""
    from ddflow.services.testselect import Selected, Selection

    guard = "tests/test_architecture_guards.py"
    (repo / "tests").mkdir(exist_ok=True)
    (repo / guard).write_text('GOVERNS = ("ddflow/**",)\ndef test_ratchet():\n    pass\n')
    sel = Selection(
        base="main",
        changed=["ddflow/api/family_schema.py"],
        tests=[Selected(guard, "imports ddflow.api.family_schema", 2)],
    )
    monkeypatch.setattr(BL.TS, "select", lambda tree, base, **kw: sel)
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_red_auto="on"))
    fid = f"{guard}::test_ratchet"
    auto = BL.auto_decision(cfg, repo, "main", [fid], {"red": True}, {})
    assert auto["accepted"] is True, auto


def test_a_whole_tree_guard_whose_govens_do_not_match_still_blocks(repo, monkeypatch) -> None:
    """The governs exclusion must not leak to a guard reached by import whose declared
    ``GOVERNS`` globs do NOT match a changed path: reaching this file by import may have
    caused its failure, so auto-accept still declines."""
    from ddflow.services.testselect import Selected, Selection

    guard = "tests/test_layout.py"
    (repo / "tests").mkdir(exist_ok=True)
    (repo / guard).write_text('GOVERNS = ("pyproject.toml",)\ndef test_layout():\n    pass\n')
    sel = Selection(
        base="main",
        changed=["ddflow/api/family_schema.py"],
        tests=[Selected(guard, "imports ddflow.api.family_schema", 2)],
    )
    monkeypatch.setattr(BL.TS, "select", lambda tree, base, **kw: sel)
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_red_auto="on"))
    fid = f"{guard}::test_layout"
    auto = BL.auto_decision(cfg, repo, "main", [fid], {"red": True}, {})
    assert auto["accepted"] is False, auto
    assert "test_layout.py" in auto["why"]


def test_a_narrow_governs_guard_reached_by_import_is_also_excluded(repo, monkeypatch) -> None:
    """A guard with a NARROW ``GOVERNS`` that matches the changed file (not whole-tree) is also
    excluded when it is reached by import: the base comparison is whole-vs-whole, so a new
    offender in it would not be ``red``. Asserts the intended direction for the declared-scope
    exclusion -- the recorded reason ("imports ...") must not re-block it."""
    from ddflow.services.testselect import Selected, Selection

    guard = "tests/test_family_schema.py"
    (repo / "tests").mkdir(exist_ok=True)
    (repo / guard).write_text(
        'GOVERNS = ("ddflow/api/family_schema.py",)\ndef test_index():\n    pass\n'
    )
    sel = Selection(
        base="main",
        changed=["ddflow/api/family_schema.py"],
        tests=[Selected(guard, "imports ddflow.api.family_schema", 2)],
    )
    monkeypatch.setattr(BL.TS, "select", lambda tree, base, **kw: sel)
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_red_auto="on"))
    fid = f"{guard}::test_index"
    auto = BL.auto_decision(cfg, repo, "main", [fid], {"red": True}, {})
    assert auto["accepted"] is True, auto


def test_a_file_reached_by_import_that_is_not_an_always_guard_still_blocks(
    repo, monkeypatch
) -> None:
    """The always-run guard exclusion must not leak to an ordinary test file reached by import:
    reaching THIS file by import may have caused its failure, so auto-accept still declines."""
    from ddflow.services.testselect import Selected, Selection

    sel = Selection(
        base="main",
        changed=["ddflow/api/family_schema.py"],
        tests=[Selected("tests/test_family_schema.py", "imports ddflow.api.family_schema", 2)],
    )
    monkeypatch.setattr(BL.TS, "select", lambda tree, base, **kw: sel)
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_red_auto="on"))
    fid = "tests/test_family_schema.py::test_agent_family"
    auto = BL.auto_decision(cfg, repo, "main", [fid], {"red": True}, {})
    assert auto["accepted"] is False, auto
    assert "test_family_schema.py" in auto["why"]


def test_a_named_after_pick_does_not_block_auto_accept(repo, monkeypatch) -> None:
    """B2e41928996: a failing test the selector picks only by the naming CONVENTION (its stem
    carried a changed file's stem, no import link) is not caused by the change, so its
    presence in the selection must not block auto-accept. The reach that blocks is a runtime
    dependency of the change (an import, a changed conftest, a changed data file); a
    "named after" pick is none of these."""
    from ddflow.services.testselect import Selected, Selection

    sel = Selection(
        base="main",
        changed=["ddflow/services/ci_scope.py"],
        tests=[Selected("tests/test_ci_scope.py", "named after ci_scope", 1)],
    )
    monkeypatch.setattr(BL.TS, "select", lambda tree, base, **kw: sel)
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_red_auto="on"))
    fid = "tests/test_ci_scope.py::test_selector_picks_it_by_name"
    auto = BL.auto_decision(cfg, repo, "main", [fid], {"red": True}, {})
    assert auto["accepted"] is True, auto


def test_a_spelled_identifier_pick_does_not_block_auto_accept(repo, monkeypatch) -> None:
    """B2e41928996: a failing test the selector picks only because its text spells a changed
    identifier (testidents -- not an import, not a changed data file) is not caused by the
    change, so it must not block auto-accept."""
    from ddflow.services.testselect import Selected, Selection

    sel = Selection(
        base="main",
        changed=["ddflow/services/ci_scope.py"],
        tests=[
            Selected(
                "tests/test_ci_enum.py",
                "names ci_scope, changed in ddflow/services/ci_scope.py",
                1,
            )
        ],
    )
    monkeypatch.setattr(BL.TS, "select", lambda tree, base, **kw: sel)
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_red_auto="on"))
    fid = "tests/test_ci_enum.py::test_spells_the_identifier"
    auto = BL.auto_decision(cfg, repo, "main", [fid], {"red": True}, {})
    assert auto["accepted"] is True, auto


def test_a_data_file_reader_still_blocks_auto_accept(repo, monkeypatch) -> None:
    """A failing test that READS a changed data file (a golden or fixture) depends on it at run
    time, so the change could have caused the failure: the reach must still block, unlike a
    pure naming-convention pick. `select` records the naming reason FIRST (`_by_name` runs before
    `_data_readers` and the first reason stays), so the reader's own reason never shows up in the
    selection -- the block is re-matched from the changed data files, not that shadowed reason
    (B2e41928996, roborev finding on the first cut)."""
    from ddflow.services.testselect import Selected, Selection

    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_golden.py").write_text(
        'def test_reads_golden():\n    data = "tests/fixtures/golden.json"\n'
    )
    sel = Selection(
        base="main",
        changed=["tests/fixtures/golden.json"],
        tests=[Selected("tests/test_golden.py", "named after golden", 1)],
    )
    monkeypatch.setattr(BL.TS, "select", lambda tree, base, **kw: sel)
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_red_auto="on"))
    fid = "tests/test_golden.py::test_reads_golden"
    auto = BL.auto_decision(cfg, repo, "main", [fid], {"red": True}, {})
    assert auto["accepted"] is False, auto
    assert "test_golden.py" in auto["why"]
