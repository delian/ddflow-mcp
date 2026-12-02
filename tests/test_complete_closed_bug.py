"""B92087f3da9: `complete --regression-test` after the bug is already closed through `bug fixed`
must say that the bug is already closed and `complete` needs no regression test (rather than
claiming the item is not the fix task of any open bug and telling the caller to run `bug fixed`).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import pass_pipeline, run_cli
from helpers import state_as_reader as state

from ddflow.api import knowledge as K
from ddflow.api import lifecycle as LC


def _seed_closed_bug(repo: Path, *, invalid: bool = False) -> str:
    run_cli(repo, "init")
    code, _o, err = run_cli(
        repo,
        "bug",
        "found",
        "--id",
        "Bclosed",
        "--summary",
        "broken",
        "--title",
        "bug closed before complete",
    )
    assert code == 0, err
    t = repo / "tests" / "test_regress.py"
    t.parent.mkdir(exist_ok=True)
    t.write_text("def test_regress():\n    assert True\n")
    node = "tests/test_regress.py::test_regress"
    if invalid:
        out = K.bug_invalid(repo, "Bclosed", reason="false positive", agent="a")
    else:
        out = K.bug_fixed(repo, "Bclosed", regression_test=[node], agent="a")
    assert out.exit == 0, out.reason
    pass_pipeline(repo, "fix-Bclosed")
    return node


def test_complete_with_regression_test_after_bug_fixed_says_already_closed(repo: Path) -> None:
    node = _seed_closed_bug(repo)
    out = LC.complete(repo, "fix-Bclosed", model="claude-opus-5", regression_test=node, agent="a")
    assert out.exit == 3
    reason = out.reason.lower()
    assert "bclosed" in reason and "already closed" in reason, out.reason
    assert "needs no --regression-test" in reason, out.reason
    assert "close a bug with `ddflow bug fixed" not in reason, out.reason
    assert state(repo).items["fix-Bclosed"].state != "done"

    # Dropping the flag completes the fix task cleanly.
    ok = LC.complete(repo, "fix-Bclosed", model="claude-opus-5", agent="a")
    assert ok.exit == 0, ok.reason
    assert state(repo).items["fix-Bclosed"].state == "done"


def test_complete_cli_with_lint_exempt_after_bug_fixed_says_already_closed(repo: Path) -> None:
    _seed_closed_bug(repo)
    code, out, err = run_cli(
        repo,
        "complete",
        "fix-Bclosed",
        "--model",
        "claude-opus-5",
        "--lint-exempt",
        "already fixed",
    )
    assert code == 3, (code, out, err)
    text = (out + err).lower()
    assert "bclosed" in text and "already closed" in text, out + err
    assert "needs no --regression-test" in text, out + err
