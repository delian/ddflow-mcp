"""The baseline-red fix task and the base tip a failure is measured on (split from test_gate_baseline_red.py)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gate_baseline_red_support import ID, _project, _sha


def test_a_baseline_red_fix_task_names_the_source_files_the_tests_exercise(
    repo, monkeypatch
) -> None:
    """B83543b98f4: `_file` passed no globs, so the baseline-red bug's fix task inherited the
    finding item's own (test) globs instead of the source files the failing tests exercise --
    the fix edits source files its own task globs never named. The filed globs must name the
    source the failing test imports."""
    from ddflow.api import gate_baseline as GB
    from ddflow.core import outcome as O
    from ddflow.services.gates.defs import GateDef

    _project(repo)  # the fake pytest fails ID on the base too
    (repo / "ddflow").mkdir()
    (repo / "ddflow" / "mod.py").write_text("VALUE = 1\n")
    (repo / "tests" / "test_x.py").write_text("import ddflow.mod\n\ndef test_a():\n    pass\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "add exercised source"], check=True)

    captured: dict = {}
    monkeypatch.setattr(
        GB,
        "bug_found",
        lambda *a, **k: captured.update(k) or O.refused("bug.found", "dup"),
    )
    cfg = SimpleNamespace(
        gates=SimpleNamespace(
            baseline_cache_ttl_s=0,
            baseline_red_auto="on",
            unit_tests_max_files=100,
            unit_tests_hub_importers=100,
            unit_tests_max_hops=2,
            unit_tests_name_max_tests=30,
        )
    )
    ev: dict = {"failed_tests": [ID]}
    gdef = GateDef(id="unit_tests", command="pytest -q tests/")
    it = SimpleNamespace(id="T1", base="main")
    outcome, why = GB.apply(
        repo,
        cfg,
        "worker",
        it,
        "unit_tests",
        gdef,
        "failed",
        ev,
        lambda g, where=None: (
            "failed",
            {"exit": 1, "failed_tests": [ID], "summary": ["1 failed in 0.1s"]},
        ),
        False,
    )
    assert outcome == "partial", why
    globs = captured.get("globs") or []
    assert "ddflow/mod.py" in globs, globs
    assert "tests/test_x.py" in globs, globs


def test_the_baseline_is_measured_on_the_base_tip_not_the_candidates_merge_base(repo) -> None:
    """B48c70b6773 corrected: the candidate forks from a red main; main then moves on and fixes
    the failing test. The baseline is measured on the base tip (the commit the ci merged --
    now green), not the candidate's own merge-base: a stale branch still failing on a commit
    main moved past is new against that tip, not red at the fork."""
    from ddflow.services.gates import baseline_red as BR
    from ddflow.services.gates.defs import GateDef

    _project(repo)  # main fails test_a (no `healthy` file)
    red = _sha(repo)
    subprocess.run(["git", "-C", str(repo), "switch", "-qc", "cand"], check=True)
    subprocess.run(["git", "-C", str(repo), "switch", "-q", "main"], check=True)
    (repo / "healthy").write_text("")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fix test_a on main"], check=True)
    green = _sha(repo)
    subprocess.run(["git", "-C", str(repo), "switch", "-q", "cand"], check=True)
    assert green != red  # main has moved: the move is the whole point of the test

    gdef = GateDef(id="unit_tests", command="./bin/pytest -q tests/")

    def run(g, where=None):
        got = subprocess.run(["sh", "-c", g.command], cwd=where, capture_output=True, text=True)
        failed = got.returncode != 0
        return (
            "failed" if failed else "passed",
            {
                "exit": got.returncode,
                "summary": [],
                "tail": got.stdout,
                "failed_tests": [ID] if failed else [],
            },
        )

    found = BR.on_base(repo, "main", gdef, [ID], run, 0, tree=repo)
    assert found["red"] is False, found
    assert found["base_sha"] == green, found


def test_a_test_main_broke_since_the_fork_is_baseline_red_not_new(repo) -> None:
    """B-ci-baseline-older-than-candidate: the candidate merges a main that BROKE a test after
    the branch forked. The baseline is measured on the base tip the candidate merged (still
    broken), not the candidate's own merge-base (green) -- otherwise main's breakage reads as
    a new failure of the branch."""
    from ddflow.services.gates import baseline_red as BR
    from ddflow.services.gates.defs import GateDef

    _project(repo, base_healthy=True)  # main passes test_a
    fork = _sha(repo)
    subprocess.run(["git", "-C", str(repo), "switch", "-qc", "cand"], check=True)
    subprocess.run(["git", "-C", str(repo), "switch", "-q", "main"], check=True)
    (repo / "healthy").unlink()  # main breaks test_a
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "break test_a on main"], check=True)
    broken = _sha(repo)
    subprocess.run(["git", "-C", str(repo), "switch", "-q", "cand"], check=True)
    assert broken != fork  # main has moved and broken the test: the whole point of the test

    gdef = GateDef(id="unit_tests", command="./bin/pytest -q tests/")

    def run(g, where=None):
        got = subprocess.run(["sh", "-c", g.command], cwd=where, capture_output=True, text=True)
        failed = got.returncode != 0
        return (
            "failed" if failed else "passed",
            {
                "exit": got.returncode,
                "summary": [],
                "tail": got.stdout,
                "failed_tests": [ID] if failed else [],
            },
        )

    found = BR.on_base(repo, "main", gdef, [ID], run, 0, tree=repo)
    assert found["red"] is True, found
    assert found["base_sha"] == broken, found
