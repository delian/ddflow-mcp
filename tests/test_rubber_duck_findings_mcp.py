"""The rest of `test_rubber_duck_findings`: split off to keep each test file under the size ratchet."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from conftest import run_cli

FAIL, NOTHING = 1, 2


def _mcp(repo, calls):
    """Drive a real server over a real pipe. Returns the parsed replies."""
    import os
    import subprocess as sp

    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root), "DDFLOW_AGENT": "mcp-test"}
    proc = sp.Popen(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "mcp"],
        stdin=sp.PIPE,
        stdout=sp.PIPE,
        stderr=sp.PIPE,
        text=True,
        bufsize=1,
        env=env,
    )
    out = []
    try:
        for rid, (method, params) in enumerate(calls, 1):
            msg = {"jsonrpc": "2.0", "method": method, "params": params}
            if method != "notifications/initialized":
                msg["id"] = rid
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            if method != "notifications/initialized":
                out.append(json.loads(proc.stdout.readline()))
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=30)
        except Exception:
            proc.kill()
    return out


def test_an_unknown_tool_argument_is_refused_not_ignored(repo):
    """Every tool schema declared `additionalProperties: false`; nothing enforced it.

    So a caller passing an argument the tool does not have got a SUCCESS and a
    different result than it asked for. Concretely: `ddflow_decision_add` had no `id`
    property, an agent passing `id="D1"` had it dropped, the decision landed under a
    generated id, and the `supersedes: ["D1"]` written moments later referenced
    nothing. An agent cannot see this — it has only the reply, and the reply said OK.
    """
    run_cli(repo, "init")
    replies = _mcp(
        repo,
        [
            (
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            ),
            ("notifications/initialized", {}),
            ("tools/call", {"name": "ddflow_status", "arguments": {"nonsense": "x"}}),
        ],
    )
    body = replies[-1]["result"]["content"][0]["text"]
    assert replies[-1]["result"]["isError"], f"an unknown argument must be an error: {body}"
    assert "nonsense" in body and "Known:" in body, body


def test_a_caller_chosen_id_survives_the_mcp_boundary(repo):
    """The three record-keeping tools must accept the id the caller will cite later."""
    run_cli(repo, "init")
    replies = _mcp(
        repo,
        [
            (
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            ),
            ("notifications/initialized", {}),
            (
                "tools/call",
                {
                    "name": "ddflow_decision_add",
                    "arguments": {
                        "id": "D1",
                        "title": "money is int",
                        "decision": "int minor units",
                    },
                },
            ),
            (
                "tools/call",
                {
                    "name": "ddflow_lesson_add",
                    "arguments": {
                        "id": "L1",
                        "title": "empty collections satisfy checks about their contents",
                    },
                },
            ),
            (
                "tools/call",
                {
                    "name": "ddflow_decision_add",
                    "arguments": {
                        "id": "D2",
                        "title": "and then it was not",
                        "decision": "use Decimal",
                        "supersedes": "D1",
                    },
                },
            ),
        ],
    )
    for r in replies[2:]:
        assert not r["result"].get("isError"), r["result"]["content"][0]["text"]

    # `--all`, because D1 is retired by D2 and the default list shows only what is in
    # force — which is right, and is also why the history has to be reachable.
    _code, out, _ = run_cli(repo, "--json", "decision", "list", "--all")
    ids = {d["id"]: d for d in json.loads(out)}
    assert {"D1", "D2"} <= set(ids), f"generated ids replaced the chosen ones: {sorted(ids)}"
    assert ids["D1"]["superseded_by"] == "D2", (
        f"the supersession referenced the id the caller chose, so it must resolve: {ids['D1']}"
    )
    _code, out, _ = run_cli(repo, "--json", "lesson", "search", "empty collections")
    assert "L1" in out, out


# -- 13. "not supplied" and "supplied as empty" are different things ------------------


def test_a_dependency_can_be_CLEARED_over_mcp(repo):
    """Over MCP a dependency could be added and never removed.

    The argv builder treated an empty string as "the caller did not supply this", so
    `ddflow_update(id="X.A", needs="")` returned success and changed nothing, while
    `ddflow update X.A --needs ""` cleared it. Breaking a cycle is precisely the
    operation that needs an empty value — and it is the operation `ddflow loops` tells
    you to perform, so the tool's own advice was unfollowable from the surface it was
    delivered on.
    """
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "PX", "--title", "PX fixture", "--globs", "x/**")
    for tid, needs in (("X.A", "X.C"), ("X.B", "X.A"), ("X.C", "X.B")):
        run_cli(
            repo,
            "task",
            "add",
            tid,
            "--title",
            "task item",
            "--phase",
            "PX",
            "--needs",
            needs,
            "--allow-unknown-needs",
            "--globs",
            f"x/{tid}",
        )
    assert run_cli(repo, "loops")[0] == FAIL, "the ring must be reported first"

    replies = _mcp(
        repo,
        [
            (
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            ),
            ("notifications/initialized", {}),
            ("tools/call", {"name": "ddflow_update", "arguments": {"id": "X.A", "needs": ""}}),
        ],
    )
    assert not replies[-1]["result"].get("isError"), replies[-1]

    _code, out, _ = run_cli(repo, "--json", "show", "X.A")
    assert json.loads(out)["needs"] == [], f"the edge is still there: {out}"
    assert run_cli(repo, "loops")[0] == NOTHING, "breaking one edge breaks the ring"


def test_an_omitted_field_is_still_left_alone(repo):
    """The over-correction to avoid: treating every absent key as a clear.

    A client that sends only the field it is changing must not wipe the others, and one
    that fills every optional property with "" is why `clearable` WAS opt-in per tool
    rather than the global rule, back when the argv path needed it. `ddflow_update` now
    goes through the typed layer, where absent and empty are simply different values;
    the behaviour this test pins is unchanged.
    """
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P1", "--title", "P1 fixture", "--globs", "core/**")
    run_cli(
        repo,
        "task",
        "add",
        "T1",
        "--phase",
        "P1",
        "--globs",
        "core/a.py",
        "--title",
        "keep me",
        "--tags",
        "alpha",
    )
    replies = _mcp(
        repo,
        [
            (
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            ),
            ("notifications/initialized", {}),
            (
                "tools/call",
                {"name": "ddflow_update", "arguments": {"id": "T1", "body": "new body"}},
            ),
        ],
    )
    assert not replies[-1]["result"].get("isError"), replies[-1]
    item = json.loads(run_cli(repo, "--json", "show", "T1")[1])
    assert item["body"] == "new body"
    assert item["title"] == "keep me", item
    assert item["globs"] == ["core/a.py"], item
    assert item["tags"] == ["alpha"], item


# -- 11. a fingerprint read in two passes is not a fingerprint -------------------------


def test_head_observes_each_shard_exactly_once(repo, monkeypatch):
    """`mark()` used to stat every shard, then walk them all AGAIN for the clock.

    An append landing between the two walks, carrying a Lamport value at or below the
    current high — a second agent whose clock is behind, which is the ordinary case on
    a shared mount — was invisible in BOTH components: the size walk had already read
    that shard, and the tail walk saw no higher Lamport. The fingerprint came back
    byte-identical to the pre-append one, `Store.stale` said "current", and the index
    served an answer that was missing events.

    That is exactly the interleaving the byte count exists to catch, defeated by the
    read order. Asserting the walk count rather than racing two processes: the defect
    IS the second walk, and a scheduler-dependent race is a test that passes on the
    machine that has the bug.
    """
    from ddflow.infra.log import EventLog

    log = EventLog(repo, "agent-a")
    log.append("session.started", "s1", {})

    walks = []
    original = EventLog.shards
    monkeypatch.setattr(
        EventLog, "shards", lambda self: (walks.append(1), original(self))[1], raising=True
    )
    log.mark()
    assert len(walks) == 1, (
        f"the size and the clock are read in {len(walks)} separate walks over the "
        f"shards, so an append landing between them is missed by both"
    )


def test_a_second_agents_append_changes_the_fingerprint_even_with_a_lower_clock(repo):
    """The byte component's whole job, stated as behaviour.

    A shard written by an agent whose Lamport clock is BEHIND the global high moves no
    high-water mark — only the byte count can see it.
    """
    from ddflow.infra.log import EventLog

    log = EventLog(repo, "agent-a")
    for _ in range(5):
        log.append("session.started", "s1", {})
    before = log.mark()

    stale_line = json.dumps(
        {"kind": "session.note", "subject": "s1", "lamport": 1, "agent": "agent-b", "data": {}}
    )
    (log.dir / "agent-b.jsonl").write_text(stale_line + "\n")

    after = log.mark()
    assert after != before, (
        f"a whole shard appeared and the fingerprint did not move: {before} == {after}"
    )
