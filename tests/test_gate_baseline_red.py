"""A ci / unit_tests failure that the base branch shows too is baseline-red (DX-gate-baseline-red).

The failing ids are run again, alone, on the base in a scratch worktree. All of them red there:
the gate is recorded `partial` with `baseline-red: <ids>, bug <id>`, a bug is filed, and
`complete` accepts the coverage gap. One of them green there (the branch's own fault): the
gate stays FAILED.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from gate_baseline_red_support import ID, _project, _sha
from whole_suite_asked import whole_suite_asked  # noqa: F401 -- autouse, by import

from ddflow.core.model import fold
from ddflow.infra.log import EventLog


def test_a_failure_the_base_shows_too_is_recorded_partial_baseline_red(repo) -> None:
    _project(repo)  # the base fails test_a: so does the item's tree
    code, out, _e = run_cli(repo, "--json", "gate", "run", "T1", "unit_tests", agent="worker")
    body = json.loads(out)
    assert body["outcome"] == "partial", body
    assert code != 1
    rec = fold(EventLog(repo).read_all(), strict=False).items["T1"].gates["unit_tests"]
    assert rec.outcome == "partial"
    assert rec.reason.startswith(f"baseline-red: {ID}, bug B"), rec.reason
    assert rec.evidence["baseline"]["red"] and rec.evidence["baseline"]["ids"] == [ID]
    bug = rec.reason.rsplit("bug ", 1)[1]
    assert bug in fold(EventLog(repo).read_all(), strict=False).bugs


def test_a_refused_baseline_bug_says_why_no_bug_is_filed(repo, monkeypatch) -> None:
    """B-baseline-bug-not-filed-silently: `bug_found` refuses (a near-duplicate is not filed),
    and the reason must reach the evidence and the reason text instead of a silent 'bug not
    filed'."""
    from ddflow.api import gate_baseline as GB
    from ddflow.core import outcome as O
    from ddflow.services.gates.defs import GateDef

    _project(repo)
    monkeypatch.setattr(
        GB,
        "bug_found",
        lambda *a, **k: O.refused("bug.found", "reads like an existing record B-baseline-red"),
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
    assert "reads like an existing record" in why, why
    assert "reads like an existing record" in ev["baseline"]["not_filed"], ev["baseline"]


def test_a_failure_the_base_does_not_show_stays_failed(repo) -> None:
    _project(repo, base_healthy=True)
    (repo / "healthy").unlink()  # the item's tree breaks what the base has
    code, out, _e = run_cli(repo, "--json", "gate", "run", "T1", "unit_tests", agent="worker")
    body = json.loads(out)
    assert code == 1 and body["outcome"] == "failed", body
    assert body["evidence"]["baseline"]["red"] is False


def test_a_new_failure_reason_names_the_commit_it_compared_with(repo) -> None:
    """B7c0121c0c4: "main" is a moving branch -- by the time the reason is read the live tip
    has changed, so `not failing on main` names a commit the branch has left behind and a
    reader cannot tell which commit was actually tested. The reason must name the commit
    (`base_sha`) it measured, not only the branch name."""
    from ddflow.api import gate_baseline as GB
    from ddflow.services.gates.defs import GateDef

    _project(repo, base_healthy=True)  # main passes test_a
    base_sha = _sha(repo)
    (repo / "healthy").unlink()  # the item's tree breaks what the base has: a new failure
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_cache_ttl_s=0, baseline_red_auto="on"))
    ev: dict = {"failed_tests": [ID]}
    gdef = GateDef(id="unit_tests", command="./bin/pytest -q tests/")
    it = SimpleNamespace(id="T1", base="main")

    def run(g, where=None):
        got = subprocess.run(["sh", "-c", g.command], cwd=where, capture_output=True, text=True)
        failed = got.returncode != 0
        return (
            "failed" if failed else "passed",
            {
                "exit": got.returncode,
                "summary": [f"1 {'failed' if failed else 'passed'} in 0.1s"],
                "tail": got.stdout,
                "failed_tests": [ID] if failed else [],
            },
        )

    outcome, why = GB.apply(repo, cfg, "worker", it, "unit_tests", gdef, "failed", ev, run, False)
    assert outcome == "failed", why
    assert ev["baseline"]["base_sha"] == base_sha
    assert f"not failing on main ({base_sha[:8]})" in why, why


def test_unattributable_failures_stay_failed(repo) -> None:
    from ddflow.services.gates import baseline_red as BR

    ev = {"failed_tests": [ID], "failed_tests_more": 3}
    assert BR.candidate_ids("unit_tests", "pytest", ev, False) == []
    assert BR.candidate_ids("unit_tests", "pytest -x", {"failed_tests": [ID]}, True) == []
    assert BR.candidate_ids("critic", "pytest", {"failed_tests": [ID]}, False) == []
    assert BR.candidate_ids("ci", "pytest", {"failed_tests": [ID]}, False) == [ID]


def test_no_ids_is_never_baseline_red(repo) -> None:
    from ddflow.services.gates import baseline_red as BR

    assert BR.on_base(repo, "main", None, [], lambda g, c: ("failed", {}))["red"] is False


def _capped_project(repo: Path, n: int) -> None:
    """A fake pytest that fails ``n`` distinct tests (``n > MAX_FAILED_TESTS`` caps the list the
    gate evidence keeps). The base fails them too: a full-suite failure the base shows is
    baseline-red (B69d1c0ff00)."""
    run_cli(repo, "init")
    (repo / "bin").mkdir()
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text(
        "".join(f"def test_a{i}():\n    pass\n" for i in range(n))
    )
    lines = ["#!/bin/sh"]
    # Fail exactly the tests named on the command line (the base measurement runs a fixed
    # list); with none named (the item's full run) fail all `n` under tests/test_x.py.
    lines.append("named=0")
    lines.append('for a in "$@"; do')
    lines.append(
        '  case "$a" in tests/test_x.py::*) echo "FAILED $a - assert 1 == 2"; named=1;; esac'
    )
    lines.append("done")
    lines.append("if [ $named -eq 0 ]; then")
    lines.append("  i=0")
    lines.append(
        f'  while [ $i -lt {n} ]; do echo "FAILED tests/test_x.py::test_a$i - assert 1 == 2"; i=$((i+1)); done'
    )
    lines.append("fi")
    lines.append('echo "=== short test summary info ==="')
    lines.append(f'echo "{n} failed in 0.1s"')
    lines.append("exit 1")
    script = repo / "bin" / "pytest"
    script.write_text("\n".join(lines) + "\n")
    script.chmod(0o755)
    (repo / ".ddflow" / "gates.toml").write_text(
        '[gate.unit_tests]\ncommand = "./bin/pytest -q tests/"\ncwd = "repo"\n'
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "project"], check=True)
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    run_cli(repo, "claim", "T1", "--no-worktree", agent="worker")


def test_a_cut_full_suite_failure_is_still_measured_on_the_base(repo) -> None:
    """B69d1c0ff00: a full-suite unit_tests failure CAPS its failing ids (checked in
    `test_unattributable_failures_stay_failed`), so the whole list must be kept aside and run on
    the base -- otherwise the gate stays failed with no baseline and `baseline_red_auto` never
    fires."""
    _capped_project(repo, 55)  # 55 > MAX_FAILED_TESTS (50): the evidence list is cut
    _code, out, _e = run_cli(repo, "--json", "gate", "run", "T1", "unit_tests", agent="worker")
    body = json.loads(out)
    assert body["outcome"] == "partial", body
    rec = fold(EventLog(repo).read_all(), strict=False).items["T1"].gates["unit_tests"]
    assert rec.outcome == "partial"
    assert rec.evidence["baseline"]["red"] is True
    assert len(rec.evidence["baseline"]["ids"]) == 55


# ---- B-baseline-branch-only-test-no-tests-ran: a probe that ran nothing measured nothing ----
