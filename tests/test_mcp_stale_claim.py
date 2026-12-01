"""Bstale-claim-half-write: a claim over a server older than the code on disk must not write
the lease and then say it failed.

The failure seen: the long-lived server held the old `Lease` class, lazily imported the new
claim code, appended `lease.acquired`, and only then raised building its return value."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from conftest import run_cli

from ddflow.services.leases import claim as claim_module
from ddflow.surfaces import mcp_codeskew as CS
from ddflow.surfaces.mcp import Server

OLD_LEASE = "Lease.__init__() got an unexpected keyword argument 'session'"


@dataclass
class _OldLease:
    """The record as a server started before the `session` field holds it."""

    holder: str = ""


@pytest.fixture
def project(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--title", "one", "--globs", "a.txt")[0] == 0
    return repo


@pytest.fixture
def stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The server armed itself on a package, then a file of that package changed."""
    root = tmp_path / "pkg"
    root.mkdir()
    module = root / "records.py"
    module.write_text("OLD = 1\n", encoding="utf-8")
    monkeypatch.setattr(CS, "_START", {})
    CS.arm(root, loaded_ns=time.time_ns())
    module.write_text("OLD = 1\nNEW = 2\n", encoding="utf-8")
    # The fresh process runs the real package, not the pretend one.
    CS._START["root"] = Path(claim_module.__file__).resolve().parents[2]
    CS._START["files"] = {}


def _call(srv: Server, arguments: dict[str, Any], name: str = "ddflow_claim") -> dict:
    reply = srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    return reply["result"]


def _text(res: dict) -> str:
    return "\n".join(c["text"] for c in res["content"])


def _events(repo: Path, kind: str) -> int:
    shards = (repo / ".ddflow" / "events").glob("*.jsonl")
    lines = (line for shard in shards for line in shard.read_text("utf-8").splitlines())
    return sum(json.loads(line)["kind"] == kind for line in lines)


def _fake_fresh(monkeypatch: pytest.MonkeyPatch, answer: tuple[int, str, str]) -> list[list[str]]:
    calls: list[list[str]] = []

    def fresh(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        calls.append(argv)
        return answer

    monkeypatch.setattr(CS, "fresh_cli", fresh)
    return calls


def _break_in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def old(*_a: Any, **_k: Any) -> Any:
        raise TypeError(OLD_LEASE)

    monkeypatch.setattr(claim_module, "Lease", old)


def test_a_claim_that_cannot_build_its_answer_writes_no_lease(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_in_process(monkeypatch)
    res = _call(Server(project), {"id": "T1", "as_agent": "me", "globs": "b.txt"})
    assert OLD_LEASE in _text(res)
    assert _events(project, "lease.acquired") == 0
    assert _events(project, "task.updated") == 0


def test_stale_server_claims_in_a_fresh_process_with_the_same_arguments(
    project: Path, stale: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_in_process(monkeypatch)
    calls = _fake_fresh(monkeypatch, (0, '{"result": "fresh-claim"}', ""))
    res = _call(
        Server(project),
        {
            "id": "T1",
            "as_agent": "me",
            "globs": "a.txt",
            "note": "n",
            "resources": "gpu:1",
            "approval": "request",
            "no_worktree": True,
            "queue": True,
            "break": True,
            "force": True,
        },
    )
    assert res["isError"] is False
    assert res["_meta"]["fresh_process"] is True and res["_meta"]["exit"] == 0
    assert "fresh-claim" in _text(res)
    (argv,) = calls
    tail = argv[argv.index("claim") :]
    assert tail[1] == "T1"
    for flag, value in (
        ("--globs", "a.txt"),
        ("--note", "n"),
        ("--resources", "gpu:1"),
        ("--approval", "request"),
    ):
        assert f"{flag}={value}" in tail
    assert {"--no-worktree", "--queue", "--break"} <= set(tail)
    assert "--force" not in argv  # over MCP an agent's force is dropped
    assert argv[argv.index("--agent") + 1] == "me"


def _forwarded_agent(project: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    calls = _fake_fresh(monkeypatch, (0, "ok", ""))
    _call(Server(project), {"id": "T1"}, name=name)
    (argv,) = calls
    return argv[argv.index("--agent") + 1].strip()


def test_an_unidentified_connection_still_claims_under_a_name(
    project: Path, stale: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _forwarded_agent(project, monkeypatch, "ddflow_claim")


@pytest.mark.parametrize("name", ["ddflow_complete", "ddflow_merge"])
def test_an_unidentified_connection_never_forwards_an_empty_agent(
    project: Path, stale: None, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """B056f13df42: `--agent ""` lets the child take an agent's `force` for a person's."""
    assert _forwarded_agent(project, monkeypatch, name)


def test_a_fresh_claim_that_could_not_answer_says_it_may_have_landed(
    project: Path, stale: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_fresh(monkeypatch, (2, "", "fresh process timed out"))
    res = _call(Server(project), {"id": "T1", "as_agent": "me"})
    assert res["isError"] is True and res["_meta"]["unavailable"] is True
    assert "may already have taken effect" in _text(res) and "ddflow show T1" in _text(res)


def test_stale_server_claim_really_claims_through_the_current_code(
    project: Path, stale: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_in_process(monkeypatch)  # this process is the old one; the child is not
    res = _call(Server(project), {"id": "T1", "as_agent": "me"})
    assert res["_meta"]["exit"] == 0, _text(res)
    assert res["isError"] is False
    code, shown, _ = run_cli(project, "show", "T1")
    assert code == 0 and "lease me" in shown
    assert (project / ".ddflow" / "worktrees" / "T1").is_dir()


def test_a_refused_fresh_claim_is_a_result_and_a_crashed_one_may_have_landed(
    project: Path, stale: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_fresh(monkeypatch, (3, "held by another", ""))
    res = _call(Server(project), {"id": "T1", "as_agent": "me"})
    assert res["isError"] is False and res["_meta"]["exit"] == 3
    assert "may already have taken effect" not in _text(res)
    _fake_fresh(monkeypatch, (1, "", "Traceback"))
    res = _call(Server(project), {"id": "T1", "as_agent": "me"})
    assert res["isError"] is True and "may already have taken effect" in _text(res)


def test_a_fresh_claim_is_asked_from_the_tree_the_caller_stands_in(
    project: Path, stale: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _fake_fresh(monkeypatch, (0, "ok", ""))
    tree = project / "elsewhere"
    srv = Server(project, "me", called_from=tree)
    _call(srv, {"id": "T1"})
    _call(srv, {"id": "T1", "as_agent": "a-subagent"})
    assert [argv[argv.index("--repo") + 1] for argv in calls] == [str(tree), str(project)]


def test_an_argument_error_on_a_stale_server_says_it_may_have_taken_effect(
    project: Path, stale: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: Any, *a: Any, **k: Any) -> Any:
        raise TypeError(OLD_LEASE)

    monkeypatch.setattr(Server, "_invoke", boom)
    res = _call(Server(project), {"id": "T1", "as_agent": "me"}, name="ddflow_heartbeat")
    assert "may already have taken effect" in _text(res)


def test_stale_server_claim_preserves_here_broke_and_claim_notes(
    project: Path, stale: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B9db1e4d066: fresh-process claim JSON must keep `here`, `broke`, and `claim_notes`."""
    from ddflow.core.outcome import OK, Outcome
    from ddflow.surfaces.declared.lifecycle_cli import claim_body

    _break_in_process(monkeypatch)
    res = _call(Server(project), {"id": "T1", "as_agent": "me"})
    assert res["_meta"]["exit"] == 0, _text(res)
    body = json.loads(res["content"][0]["text"])
    assert body["here"] is False
    assert body["broke"] == []
    assert body["claim_notes"] is None

    # Re-claiming from inside T1's worktree through the fresh process sets here=True.
    wt = project / ".ddflow" / "worktrees" / "T1"
    res2 = _call(Server(project, "me", called_from=wt), {"id": "T1"})
    assert res2["_meta"]["exit"] == 0, _text(res2)
    body2 = json.loads(res2["content"][0]["text"])
    assert body2["here"] is True

    # Non-empty broke and claim_notes are preserved by claim_body.
    out = Outcome(
        OK,
        data={
            "item": "T1",
            "holder": "me",
            "worktree": str(wt),
            "branch": "ddflow/T1",
            "base": "main",
            "rebound": True,
            "here": True,
            "port": None,
            "port_advice": "",
            "broke": [{"item": "T0", "holder": "old", "idle_s": 999}],
            "claim_notes": [{"guard": "drift", "text": "heads up"}],
            "globs": ["a.txt"],
            "tree": {"why": "rebound"},
        },
    )
    projected = claim_body(out, {})
    assert projected["here"] is True
    assert projected["broke"] == [{"item": "T0", "holder": "old", "idle_s": 999}]
    assert projected["claim_notes"] == [{"guard": "drift", "text": "heads up"}]


def test_stale_server_forwards_allow_older_version(
    project: Path, stale: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B9db1e4d066: fresh-process route forwards `allow_older_version` end-to-end and rejects non-strings."""
    from test_upgrade_stamp import stamp_newer

    stamp_newer(project)
    _break_in_process(monkeypatch)

    # Without allow_older_version, the fresh CLI refuses the skewed write with exit 3.
    refused = _call(Server(project), {"id": "T1", "as_agent": "me"})
    assert refused["_meta"]["exit"] == 3, _text(refused)

    # Non-string allow_older_version returns the same bad-arguments error as the in-process path.
    bad = _call(Server(project), {"id": "T1", "as_agent": "me", "allow_older_version": True})
    assert bad["isError"] is True
    assert "bad arguments: allow_older_version must be a string" in _text(bad)

    # Real fresh-process execution with allow_older_version overrides skew and succeeds.
    res = _call(
        Server(project),
        {"id": "T1", "as_agent": "me", "allow_older_version": "operator insisted"},
    )
    assert res["isError"] is False and res["_meta"]["exit"] == 0, _text(res)
    assert _events(project, "skew.overridden") == 1
    code, shown, _ = run_cli(project, "show", "T1")
    assert code == 0 and "lease me" in shown

