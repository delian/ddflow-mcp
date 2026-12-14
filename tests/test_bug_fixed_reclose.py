"""B-bug-fixed-reclose-silent: a fixed bug has one immutable closure record."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import _load
from ddflow.api import knowledge as K
from ddflow.infra.log import EventLog

OK, REFUSED = 0, 3


def _commit(repo: Path, text: str) -> str:
    (repo / "change.txt").write_text(text)
    subprocess.run(["git", "-C", str(repo), "add", "change.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", text], check=True)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_bug_fixed_when_already_fixed_refuses_and_preserves_the_first_close(repo: Path) -> None:
    run_cli(repo, "init")
    first_landing = _commit(repo, "first fix")
    second_landing = _commit(repo, "unrelated later commit")
    assert K.bug_found(repo, id="B1", summary="already fixed", no_task=True).exit == OK
    first = K.bug_fixed(
        repo,
        "B1",
        regression_test="spec/first.sh",
        verify_regression=False,
        verify_reason="the first closure was verified elsewhere",
        landed=first_landing,
    )
    assert first.exit == OK, first.reason
    (original,) = [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]

    again = K.bug_fixed(
        repo,
        "B1",
        regression_test="spec/replacement.sh",
        verify_regression=False,
        verify_reason="a repeated close must not replace the original",
        landed=second_landing,
    )

    assert again.exit == REFUSED, again
    assert "already closed as fixed" in again.reason, again.reason
    closes = [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]
    assert [e.id for e in closes] == [original.id], "a second close was recorded"
    assert closes[0].data["landed"] == first_landing
    bug = _load(repo)[2].bugs["B1"]
    assert bug.fixed_at == original.ts
    assert bug.regression_test == "spec/first.sh"
