"""`complete --check` accounts for the bug closure its regression test will perform."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from conftest import pass_pipeline, run_cli

from ddflow.core.model import fold
from ddflow.infra.log import EventLog


def _commit(tree: Path, message: str) -> None:
    subprocess.run(["git", "-C", str(tree), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tree), "commit", "-qm", message], check=True, capture_output=True
    )


def _merged_fix(repo: Path) -> str:
    run_cli(repo, "init")
    (repo / "src.py").write_text("def f():\n    return 1\n")
    run_cli(repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest -q")
    _commit(repo, "unfixed source")
    run_cli(
        repo,
        "bug",
        "found",
        "--id",
        "B1",
        "--summary",
        "f returns one",
        "--globs",
        "src.py,tests/test_f.py",
    )
    code, _out, err = run_cli(repo, "claim", "fix-B1")
    assert code == 0, err
    code, out, err = run_cli(repo, "--json", "show", "fix-B1")
    assert code == 0, err
    wt = Path(json.loads(out)["worktree"])
    (wt / "src.py").write_text("def f():\n    return 2\n")
    (wt / "tests").mkdir()
    (wt / "tests" / "test_f.py").write_text(
        "from src import f\n\n\ndef test_f():\n    assert f() == 2\n"
    )
    _commit(wt, "fix f and add its regression test")
    pass_pipeline(repo, "fix-B1")
    code, out, err = run_cli(repo, "merge", "fix-B1")
    assert code == 0, out + err
    return "tests/test_f.py::test_f"


def test_complete_check_accounts_for_the_given_regression_test(repo: Path) -> None:
    node = _merged_fix(repo)
    events = sorted((repo / ".ddflow" / "events").glob("*.jsonl"))
    before = [path.read_bytes() for path in events]

    code, out, err = run_cli(repo, "complete", "fix-B1", "--check", agent="bot")
    assert code == 1 and "fixes open bug(s) B1" in out + err, out + err

    code, out, err = run_cli(
        repo,
        "complete",
        "fix-B1",
        "--check",
        "--regression-test",
        node,
        "--model",
        "claude-opus-5",
        agent="bot",
    )
    text = out + err
    assert code == 0, text
    assert node in text and "will be proven at completion" in text, text
    assert "fixes open bug(s)" not in text, text

    state = fold(EventLog(repo).read_all(), strict=False)
    assert state.items["fix-B1"].state != "done"
    assert state.bugs["B1"].open
    assert [path.read_bytes() for path in events] == before
