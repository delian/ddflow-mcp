"""`review triage` without --gate (bug Bca71987363).

Finding numbers are per gate. An omitted --gate used to default to `critic`, so a verdict
meant for a rubber_duck finding landed on critic's finding of the same number.
"""

from __future__ import annotations

import stat
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

import ddflow.api.review as api
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog

OK, FAIL = 0, 1


@pytest.fixture(autouse=True)
def _in_repo(repo, monkeypatch):
    """A command reviewer's git state is watched in the PROCESS cwd (services.review
    `_chat_command`). Left in the real checkout, any other worktree's commit or stash
    flips the review to `unavailable` -- the load flake of bug B77b32b1bdb."""
    monkeypatch.chdir(repo)


def _fake_reviewer(cli: Path, claim: str = "something wrong") -> None:
    cli.write_text(
        "#!/bin/sh\nin=$(cat)\n"
        f'printf "FINDING HIGH a.py:1\\n{claim}\\n\\n"\n'
        'echo "STATUS: FINDINGS 1"\n'
    )
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)


def _setup(
    repo: Path, tmp_path: Path, gates=("critic", "rubber_duck"), *, same_finding: bool = True
) -> None:
    """Each gate reviewed, each round one finding: the same one under every gate, the way
    a combined review raises it, or with ``same_finding=False`` a different one per gate."""
    cli = tmp_path / "fake-reviewer"
    _fake_reviewer(cli)
    run_cli(repo, "init")
    names = ", ".join(f'"{g}"' for g in gates)
    (repo / ".ddflow" / "config.toml").write_text(
        "[worktree]\nenabled = false\n"
        f'[[reviewer]]\nname = "fake"\nkind = "command"\ncommand = "{cli}"\n'
        f'model = "gemini-2.5-pro"\ngates = [{names}]\nhedge = 1\n'
    )
    run_cli(repo, "task", "add", "T1", "--title", "add file", "--globs", "*.py")
    (repo / "a.py").write_text("x = 1\n")
    for g in gates:
        if not same_finding:
            _fake_reviewer(cli, f"something wrong for {g}")
        assert api.review(repo, gate=g, item="T1").data["outcome"] == "failed"


def _triaged(repo: Path) -> list:
    return [e for e in EventLog(repo).read_all() if e.kind == "review.triaged"]


def _cli(repo, *extra):
    return run_cli(
        repo,
        "review",
        "triage",
        "T1",
        "--finding",
        "1",
        "--refuted",
        "--probe",
        "`pytest -k probe`: ran it",
        *extra,
    )


def test_omitted_gate_is_refused_when_two_gates_have_findings(repo, tmp_path):
    _setup(repo, tmp_path)
    code, _out, err = _cli(repo)
    assert code == FAIL and "critic" in err and "rubber_duck" in err and "--gate" in err, err
    assert _triaged(repo) == []
    out = api.triage(repo, "T1", finding=1, verdict="refuted", probe="`pytest -k probe`: ran it")
    assert out.exit == FAIL and "rubber_duck" in out.reason and "critic" in out.reason
    assert _triaged(repo) == []


def test_omitted_gate_resolves_the_only_gate_with_findings_and_says_which(repo, tmp_path):
    _setup(repo, tmp_path, gates=("rubber_duck",))
    code, out, err = _cli(repo)
    assert code == OK, err
    assert "rubber_duck" in out
    events = _triaged(repo)
    assert len(events) == 1 and events[0].data["gate"] == "rubber_duck"


def test_explicit_gate_is_unchanged(repo, tmp_path):
    """Number 1 is a different finding on each gate here: the verdict stays on the gate it
    names. The same finding under both gates answers on both (test_review_triage_combined)."""
    _setup(repo, tmp_path, same_finding=False)
    code, _out, err = _cli(repo, "--gate", "rubber_duck")
    assert code == OK, err
    assert [e.data["gate"] for e in _triaged(repo)] == ["rubber_duck"]


def test_mcp_omitted_gate_is_refused_with_two_gates(repo, tmp_path):
    from ddflow.surfaces.mcp import Server

    _setup(repo, tmp_path)
    args = {"id": "T1", "finding": 1, "verdict": "refuted", "probe": "`pytest -k one`: ran it"}
    call = {"name": "ddflow_review_triage", "arguments": args}
    reply = Server(repo).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call})
    assert reply["result"].get("isError") and "per gate" in str(reply), reply
    assert _triaged(repo) == []


def test_a_gate_with_undigested_findings_still_counts_as_having_findings(repo, tmp_path):
    """Review round 1: filtering on the digest let the one digested gate win silently."""
    from ddflow.core.model import fold

    _setup(repo, tmp_path)
    log = EventLog(repo)
    st = fold(log.read_all(), strict=False).items["T1"]
    ev = dict(st.gates["rubber_duck"].evidence)
    ev["chunk_findings"] = [{"severity": "LOW", "title": "old"}]  # no digest
    log.append("gate.failed", "T1", {"gate": "rubber_duck", "evidence": ev})
    out = api.triage(repo, "T1", finding=1, verdict="refuted", probe="`pytest -k probe`: ran it")
    assert out.exit == FAIL and "critic" in out.reason and "rubber_duck" in out.reason
    assert _triaged(repo) == []


def test_omitted_gate_with_no_findings_anywhere_is_refused_without_naming_a_default(repo, tmp_path):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "*.py")
    out = api.triage(repo, "T1", finding=1, verdict="refuted", probe="`pytest -k probe`: ran it")
    assert out.exit == FAIL and "any gate" in out.reason and "critic" not in out.reason


def test_review_outcome_does_not_depend_on_git_activity_outside_the_repo(
    repo, tmp_path, monkeypatch
):
    """B77b32b1bdb: forces the path the flake took. A checkout other than the test repo
    moves while the reviewer runs (a sibling lane's commit or stash); the review must
    still be `failed` (it found something), not `unavailable`."""
    from ddflow.services.review import engine

    ticks = iter(range(1_000_000))
    real = engine.git_state

    # The reviewer's own frozen snapshot of the repo is where a command reviewer runs and is
    # watched, so it belongs to the review's tree. Record exactly the scratch trees this
    # review makes rather than guess at their names.
    snapshots: set[Path] = set()
    real_scratch = W.scratch_tree

    @contextmanager
    def scratch_tree(root, ref, **kwargs):
        with real_scratch(root, ref, **kwargs) as scratch:
            # only a review snapshot (the reviewer's `ddflow-review-` prefix) OF the repo
            # under review is the review's tree
            if (
                scratch.path is not None
                and kwargs.get("prefix") == "ddflow-review-"
                and Path(root).resolve() == repo.resolve()
            ):
                snapshots.add(Path(scratch.path).resolve())
            yield scratch

    monkeypatch.setattr(W, "scratch_tree", scratch_tree)

    def state(where):
        here = Path(where).resolve()
        if here == repo.resolve() or any(s in (here, *here.parents) for s in snapshots):
            return real(where)
        return {"head": str(next(ticks))}  # any other checkout: a new state on every look

    monkeypatch.setattr(engine, "git_state", state)
    _setup(repo, tmp_path)  # asserts both reviews come back "failed"
