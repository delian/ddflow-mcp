"""A gate record that was refused says no outcome: nothing was recorded (B20e2e159f5).

Trial 6 got ``"outcome": "passed"`` at the top level beside ``refusal.outcome: refused``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli

LANE = "lane-a"


@pytest.fixture
def repo(tmp_path) -> Path:
    where = installed_project(
        tmp_path / "p", ["task", "add", "T1", "--title", "one", "--globs", "a.py"]
    )
    assert run_cli(where, "claim", "T1", agent=LANE)[0] == 0
    return where


#: What a record is refused for -> its gate and further arguments.
REFUSED = {
    "nothing implemented": {"gate": "implement", "evidence": "all done"},
    "no such commit was reviewed": {"gate": "critic", "model": "x", "reviewed_sha": "0" * 40},
}


def _over_mcp(repo: Path, args: dict) -> dict:
    from ddflow.surfaces import mcp

    given = {"action": "record", "id": "T1", "outcome": "passed", "as_agent": LANE, **args}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    msg["params"] = {"name": "ddflow_gate", "arguments": given}
    result = mcp.Server(repo).handle(msg)["result"]
    assert result["_meta"]["exit"] == 3, result
    return json.loads(result["content"][0]["text"])


def _in_the_shell(repo: Path, args: dict) -> dict:
    more = [x for k, v in args.items() if k != "gate" for x in (f"--{k.replace('_', '-')}", v)]
    line = ("--json", "gate", "record", "T1", args["gate"], "--outcome", "passed", *more)
    code, out, err = run_cli(repo, *line, agent=LANE)
    assert code == 3, (code, out, err)
    return json.loads(out)


@pytest.mark.parametrize("why", REFUSED)
@pytest.mark.parametrize("door", [_over_mcp, _in_the_shell], ids=["mcp", "json"])
def test_a_refused_record_names_no_outcome(repo, door, why):
    body = door(repo, REFUSED[why])
    assert not body.get("outcome"), "nothing was recorded"
    assert "passed" not in json.dumps({k: v for k, v in body.items() if k != "refusal"})
    if "refusal" in body:
        assert body["refusal"]["outcome"] == "refused" and body["refusal"]["reason"]


def _no(*_a, **_kw):
    return "it cannot be taken"


def _raise(*_a, **_kw):
    raise ValueError("it cannot be written")


@pytest.mark.parametrize(
    "name, instead, code",
    [
        ("HR.hand_record", lambda *_a, **_kw: ("it cannot be taken", {}), 3),
        ("_implement_without_commits", _no, 3),
        ("_unconfigured_route", _no, 3),
        ("R.record_measured", _raise, 1),
    ],
)
def test_every_way_a_record_is_turned_down_names_no_outcome(repo, monkeypatch, name, instead, code):
    from ddflow.api.gates import _run

    owner, _, attr = name.rpartition(".")
    monkeypatch.setattr(getattr(_run, owner) if owner else _run, attr, instead)
    out = _run.record(repo, "T1", "research", outcome="passed", agent=LANE)
    assert out.exit == code and out.reason.startswith("it cannot be"), out
    assert out.data["outcome"] == "" and out.data["gate"] == "research"


def test_a_record_that_is_taken_still_says_its_outcome(repo):
    body_args = {"gate": "research", "evidence": "read it", "command": "true", "exit_code": "0"}
    line = [x for k, v in body_args.items() if k != "gate" for x in (f"--{k.replace('_', '-')}", v)]
    code, out, err = run_cli(
        repo, "--json", "gate", "record", "T1", "research", "--outcome", "passed", *line, agent=LANE
    )
    assert code == 0, (out, err)
    assert json.loads(out)["outcome"] == "passed"
