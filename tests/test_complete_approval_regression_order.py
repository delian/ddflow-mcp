"""Bcb42cfc9a6: a `complete --approval ID` whose regression-test closure is then refused by
`bug fixed` (the named test PASSES on the unfixed tree) must leave the operator's single-use
approval unspent: the use is recorded only once the bug closed."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import pass_pipeline, run_cli

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP

OK = 0

#: Fails while `src.f()` returns 1 (the base) and passes once it returns 2 (the fix).
FAILS_FIRST = (
    "import pathlib, sys\n"
    "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))\n"
    "from src import f\n\n\n"
    "def test_f():\n"
    "    assert f() == 2\n"
)
ALWAYS_PASSES = "def test_always():\n    assert True\n"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def _state(repo):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _commit(tree: Path, msg: str) -> None:
    subprocess.run(["git", "-C", str(tree), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", msg], check=True, capture_output=True)


def _complete(repo, *extra):
    return run_cli(repo, "complete", "fix-B1", "--model", "claude-opus-4", *extra, agent="bot")


def _case(repo: Path) -> None:
    """Bug B1 and its fix task, merged, with ONE gate (dedupe) left unrecorded: completing
    it needs the operator's override. Two tests exist: one that fails without the fix, and
    one that always passes (so `bug fixed` refuses it after the override was checked)."""
    run_cli(repo, "init")
    (repo / "src.py").write_text("def f():\n    return 1\n")
    cmd = f"{sys.executable} -m pytest -q"
    run_cli(repo, "config", "--set", "gate.unit_tests.command", cmd)
    _commit(repo, "src, and a runner that can run a node id")
    run_cli(repo, "bug", "found", "--id", "B1", "--summary", "f returns 1")
    code, _out, err = run_cli(repo, "claim", "fix-B1")
    assert code == OK, err
    code, out, err = run_cli(repo, "--json", "show", "fix-B1")
    raw = json.loads(out)["worktree"]
    wt = Path(raw) if Path(raw).is_absolute() else repo / raw
    (wt / "src.py").write_text("def f():\n    return 2\n")
    (wt / "tests").mkdir(exist_ok=True)
    (wt / "tests" / "test_f.py").write_text(FAILS_FIRST)
    (wt / "tests" / "test_always.py").write_text(ALWAYS_PASSES)
    _commit(wt, "fix f")
    pass_pipeline(repo, "fix-B1", omit=("dedupe",))
    code, out, err = run_cli(repo, "merge", "fix-B1")
    assert code == OK, (out, err)


def test_a_refused_regression_closure_does_not_spend_the_approval(repo):
    _case(repo)
    good, passes = "tests/test_f.py::test_f", "tests/test_always.py::test_always"

    code, _o, err = _complete(repo, "--approval", "request", "--regression-test", good)
    assert code == 3, err
    ask_id = re.search(r"approval (Q[0-9a-f]+)", err).group(1)
    digest = asks_of(_state(repo))[ask_id]["digest"]
    code, _o, err = run_cli(repo, "approvals", "approve", ask_id, "--digest", digest[:12])
    assert code == 0, err

    # A test that passes on the unfixed tree: `bug fixed` refuses it, after the override was
    # checked -- which used to have spent the single-use approval already.
    code, out, err = _complete(repo, "--approval", ask_id, "--regression-test", passes)
    assert code != 0 and "passes" in (out + err).lower(), (code, out, err)
    asks = asks_of(_state(repo))
    assert list(asks) == [ask_id], asks
    assert asks[ask_id]["used"] == 0, asks[ask_id]
    assert asks[ask_id]["state"] == "answered"

    # Positive proof: the same approval still completes with the corrected closure, and is
    # spent exactly once, by that completion.
    code, out, err = _complete(repo, "--approval", ask_id, "--regression-test", good)
    assert code == 0, (out, err)
    assert asks_of(_state(repo))[ask_id]["used"] == 1
