"""The application layer: wire-shape parity between the CLI and MCP surfaces.

Split from tests/test_api_layer.py (rule r-small-files); helpers live in api_layer_support.py.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from api_layer_support import (
    FAIL,
    MAX_CLOCK_SKEW_S,
    MIGRATED_WIRE_SHAPES,
    NOTHING,
    TEXT_BODIED,
    WRITES_NOT_COMPARABLE,
    _differing_paths,
    _surfaces_agree,
)
from conftest import run_cli

from ddflow.surfaces.mcp import TOOLS

#: A contract test of generated or shared content (a new typed tool without its wire-shape row): a change to files no import reaches
#: can break it, so every selected ci runs it (GM-guard-tier).
ALWAYS = True

#: How far apart the CLI's and the MCP call's readings of one clock age may be (seconds):
#: they run one after the other, so a loaded host gives seconds, never minutes.
MAX_AGE_SKEW_S = 60

#: doctor's uncommitted-shard note: "... shard(s) not committed (agent-x (2s)): ...".
_SHARD_AGE = re.compile(r"(shard\(s\) not committed \(\S+ \()(\d+)s\)")


def _same_document(tool: str, cli_out: str, text: str) -> None:
    """The CLI's and the MCP call's text are one document. `run_cli` strips nothing, so the
    only permitted difference is the trailing newline and ONE clock reading, the shard age,
    which the two calls read seconds apart: that phrase is masked and its two ages must
    still be within `MAX_AGE_SKEW_S`, so a wrong age is still caught."""
    ages = [[int(m.group(2)) for m in _SHARD_AGE.finditer(t)] for t in (cli_out, text)]
    assert len(ages[0]) == len(ages[1]) and all(
        abs(a - b) <= MAX_AGE_SKEW_S for a, b in zip(*ages, strict=True)
    ), f"{tool}: shard ages {ages[0]} vs {ages[1]} differ by more than {MAX_AGE_SKEW_S}s"

    def mask(doc: str) -> str:
        return _SHARD_AGE.sub(r"\g<1>Ns)", doc.rstrip("\n"))

    assert mask(text) == mask(cli_out), (
        f"{tool}: the two surfaces render different documents\n"
        f"CLI: {cli_out[:300]!r}\nMCP: {text[:300]!r}"
    )


@pytest.mark.parametrize("tool", sorted(MIGRATED_WIRE_SHAPES))
def test_a_migrated_tool_reproduces_its_CLI_json_exactly(repo, tool):
    """One test for every migration, present and future.

    Compares the two payloads WITHOUT indexing into either. The bespoke version of this
    reached for `["findings"]` on the MCP side, which validated the contents while
    accommodating the exact shape change it was written to prevent -- so the
    generalisation is not tidiness, it is the thing that makes the check honest.
    """
    import json as _json

    # A real `ddflow mcp` runs through cli.main, which registers the command table `doctor`
    # checks references against (Bc782b6c724); an in-process server needs the import too.
    import ddflow.surfaces.cli  # noqa: F401
    from ddflow.surfaces.mcp import Server

    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P1", "--title", "P")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--phase", "P1", "--globs", "a.py")
    # `task add --needs` refuses an unknown id (2ee73119e); --allow-unknown-needs names the
    # not-yet-added B, so the second add seeds the edge back and the cycle exists.
    run_cli(
        repo, "task", "add", "A", "--title", "A fixture", "--needs", "B", "--allow-unknown-needs"
    )
    run_cli(
        repo, "task", "add", "B", "--title", "B fixture", "--needs", "A"
    )  # a cycle, so findings exist
    # A decision with an EXPLICIT id, governing T1's globs, so the decision tools have
    # something to return. An auto id would be content-addressed and unrepeatable, and
    # a comparison of two empty bodies passes without proving anything.
    run_cli(
        repo,
        "decision",
        "add",
        "--id",
        "D1",
        "--title",
        "D",
        "--decision",
        "use the typed layer",
        "--globs",
        "a.py",
    )
    # A rule with an explicit id, so the rule tools have a row to compare, not two empties.
    run_cli(
        repo, "rule", "add", "--id", "r-test", "--title", "Test rule", "--content", "test content"
    )
    # A lesson with an explicit id, so `ddflow_lesson_show` has a real lesson to return
    # and the two surfaces compare a lesson, not two refusals.
    run_cli(
        repo,
        "lesson",
        "add",
        "--id",
        "L1",
        "--title",
        "pin the grammar",
        "--why",
        "a",
        "--how",
        "b",
    )
    # A fixed probe result for every companion, so neither surface shells out to detect
    # one. Each probe runs the real tool (npx, docker, ...) with a timeout, and two live
    # probes need not agree: under load one times out (`unknown`) while the other
    # answers (`installed`), and the comparison fails on the machine, not on a surface.
    # `flipflop` makes that disagreement certain instead of load-dependent. Its probe
    # cannot be spawned during the CLI call (no interpreter line: exec format error, the
    # same "could not tell" a timeout gives, and likewise never cached) and answers
    # during the MCP call, so a test that lets the surfaces probe live fails every run.
    from ddflow.services import companions

    probe = repo / "flipflop-probe"
    probe.write_text("not a program\n", "utf-8")
    probe.chmod(0o755)
    (repo / ".ddflow" / "companions.toml").write_text(
        f'[[companion]]\nid = "flipflop"\nkind = "cli"\ndetect = ["{probe}"]\n', "utf-8"
    )
    companions._write_cache(
        repo, {c.id: (c.id != "optmem", f"fixed for {c.id}") for c in companions.load(repo)}
    )

    argv, arguments = MIGRATED_WIRE_SHAPES[tool]
    # `--json` is passed for the JSON tools only. A text-bodied tool ignores it today,
    # but passing it would encode "these are the same kind of thing" into the check that
    # exists to tell them apart.
    head = [] if tool in TEXT_BODIED else ["--json"]
    _code, cli_out, _err = run_cli(repo, *head, *argv)
    from_cli = None if tool in TEXT_BODIED else _json.loads(cli_out)
    probe.write_text("#!/bin/sh\nexit 0\n", "utf-8")  # flipflop now answers: see above

    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
    )
    text = reply["result"]["content"][0]["text"]

    if tool in TEXT_BODIED:
        # Document against document: the trailing newline `print` adds and one bounded clock
        # reading (doctor's shard age) are the only permitted differences.
        _same_document(tool, cli_out, text)
        assert text.strip(), f"{tool} returned an empty document"
        return

    from_mcp_text = text
    start = min((i for i in (text.find("["), text.find("{")) if i != -1), default=-1)
    assert start != -1, f"{tool} returned no JSON body: {from_mcp_text[:200]}"
    from_mcp = _json.loads(text[start:])

    assert type(from_mcp) is type(from_cli), (
        f"{tool}: the MCP body is a {type(from_mcp).__name__} and the CLI's is a "
        f"{type(from_cli).__name__} — a migration changed the wire shape"
    )
    # The five bounded reads (B-mcp-payload-bound) are the deliberate exception: the MCP
    # body is the CLI's body put through `mcp_bound`, and nothing else. Their cuts are
    # pinned by tests/test_mcp_payload_bound.py.
    from ddflow.surfaces.mcp_bound import BOUNDS

    if tool in BOUNDS:
        # MCP tags the bounded body; the bound itself works on the untagged one
        tag = from_cli.pop("schema", None) if isinstance(from_cli, dict) else None
        from_cli = BOUNDS[tool](from_cli, arguments)[0]
        if tag and isinstance(from_cli, dict):
            from_cli = {"schema": tag, **from_cli}
    assert _surfaces_agree(tool, from_mcp, from_cli), (
        f"{tool}: the surfaces disagree at {_differing_paths(tool, from_cli, from_mcp)}"
        f"\nCLI: {from_cli}\nMCP: {from_mcp}"
    )


def test_every_typed_tool_has_a_wire_shape_row():
    """A migration without a row is a migration nothing checks. The map is the ratchet:
    `ARGV_TOOLS_CEILING` counts what is left, this covers what has moved."""
    typed = {n for n, s in TOOLS.items() if "api" in s}
    unchecked = typed - set(MIGRATED_WIRE_SHAPES) - WRITES_NOT_COMPARABLE
    assert not unchecked, (
        f"migrated with no wire-shape row: {sorted(unchecked)}. Add one to "
        f"MIGRATED_WIRE_SHAPES so the contract is checked."
    )


def test_a_measured_field_cannot_make_the_surfaces_disagree():
    """Bug Ba0904a2430: the parity COMPARISON (not just the helper) must ignore measured
    values while keeping every key and the value's type, so a real disagreement still
    fails. It calls `_surfaces_agree`, the same function the migrated-tool test runs."""
    one = {"runs": [{"tests": 1, "outcome": "could_not_run", "seconds": 0.0}]}
    two = {"runs": [{"tests": 1, "outcome": "could_not_run", "seconds": 0.01}]}
    assert _surfaces_agree("ddflow_bisect", one, two), "0.0 and 0.01 differ only by clock"
    extra = {"runs": [{"tests": 1, "outcome": "could_not_run", "detail": "x", "seconds": 0.01}]}
    assert not _surfaces_agree("ddflow_bisect", one, extra), "a real field difference remains"
    missing = {"runs": []}
    assert not _surfaces_agree("ddflow_bisect", one, missing), "a missing run remains"
    none = {"runs": [{"tests": 1, "outcome": "could_not_run", "seconds": None}]}
    assert not _surfaces_agree("ddflow_bisect", one, none), "a type difference remains"
    assert not _surfaces_agree("ddflow_other", one, two), "only the measuring tools mask"


def test_a_dispatch_deadline_read_a_second_apart_is_not_a_disagreement():
    """B4a595b2f2d: an action's `deadline_at` is the clock of each call plus the lease TTL,
    and the same number is printed in the body's `text` (and in an unavailable action's
    `question`). The CLI and the MCP call are made one after the other, so about half the
    runs gave two numbers. The second body is read on the first one's clock, within a
    bound: the TTL is still compared, every other field and character still counts, and
    a failure names the path that differs."""
    t0 = 1795787649

    def plan(deadline, item="T1", budget=8):
        return {
            "schema": "dispatch@1",
            "actions": [
                {
                    "id": f"fill:{item}",
                    "item": item,
                    "deadline_at": deadline,
                    "question": f"Fill {item} manually before {deadline}: ddflow claim {item}.",
                }
            ],
            "text": f"fill {item} [owner a; deadline {deadline}; budget {budget}]: ddflow claim {item}",
        }

    agree, paths = _surfaces_agree, _differing_paths
    assert agree("ddflow_dispatch", plan(t0), plan(t0 + 1)), "one second apart, text included"
    assert agree("ddflow_dispatch", plan(t0 + MAX_CLOCK_SKEW_S), plan(t0)), "either order"
    assert paths("ddflow_dispatch", plan(t0), plan(t0 + 1)) == []
    # a wrong span is not a clock reading: another TTL, a dropped TTL, another unit
    for wrong in (t0 + 3300, t0 + MAX_CLOCK_SKEW_S + 1, 0, t0 * 1000, None, str(t0 + 1)):
        assert not agree("ddflow_dispatch", plan(t0), plan(wrong)), wrong
    # everything else still counts, in the structure and in the text
    assert not agree("ddflow_dispatch", plan(t0), plan(t0 + 1, "T2")), "another item"
    assert not agree("ddflow_dispatch", plan(t0), plan(t0 + 1, budget=7)), "another text"
    assert paths("ddflow_dispatch", plan(t0), plan(t0 + 1, budget=7)) == [
        "$.text: 'fill T1 [owner a; deadline 1795787649; budget 8]: ddflow claim T1'"
        " != 'fill T1 [owner a; deadline 1795787649; budget 7]: ddflow claim T1'"
    ]
    lost = plan(t0 + 1)
    lost["actions"] = []
    assert not agree("ddflow_dispatch", plan(t0), lost), "a missing action"
    stale_text = plan(t0 + 1)
    stale_text["text"] = plan(t0 + 5)["text"]
    assert not agree("ddflow_dispatch", plan(t0), stale_text), "text of another reading"
    assert not agree("ddflow_lanes", plan(t0), plan(t0 + 1)), "for the tools that declare it only"


def test_a_migrated_tool_gives_both_surfaces_the_SAME_data(repo):
    """The property the typed layer exists for, asserted rather than assumed.

    `cmd_loops` used to build its JSON body and its human paragraph independently — two
    renderings of one answer, kept in step by hand. That is the shape that printed a
    coverage gap to humans only, invisible to the agent reading JSON that most needed
    it. Now both derive from one `Outcome`, and this checks they have not drifted apart
    again.
    """
    import json as _json

    from ddflow.surfaces.mcp import Server

    run_cli(repo, "init")
    # `task add --needs` refuses an unknown id (2ee73119e); --allow-unknown-needs names the
    # not-yet-added B, so the second add seeds the edge back and the cycle exists.
    run_cli(
        repo, "task", "add", "A", "--title", "A fixture", "--needs", "B", "--allow-unknown-needs"
    )
    run_cli(
        repo, "task", "add", "B", "--title", "B fixture", "--needs", "A"
    )  # a real cycle, so findings exist

    _code, cli_out, _err = run_cli(repo, "--json", "loops")
    from_cli = _json.loads(cli_out)
    assert from_cli, "no findings at all; this test would prove nothing"

    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_loops", "arguments": {}},
        }
    )
    text = reply["result"]["content"][0]["text"]
    # Parsed WITHOUT reaching into a key. The first version indexed `["findings"]`, which
    # validated the contents while missing that the top-level SHAPE had changed from an
    # array to an object -- the exact break it was written to prevent, hidden by the
    # test's own accommodation of it.
    start = min((i for i in (text.find("["), text.find("{")) if i != -1), default=-1)
    from_mcp = _json.loads(text[start:])
    assert isinstance(from_mcp, list), f"the MCP body is no longer an array: {text[:200]}"
    assert from_mcp == from_cli, (
        f"the two surfaces disagree about the same answer:\nCLI: {from_cli}\nMCP: {from_mcp}"
    )


def test_a_migrated_tool_keeps_its_exit_contract(repo):
    """Migration must not silently renumber exit codes. `loops` returns 1 when there
    are findings and 2 when there are none — callers branch on that, and "loops found"
    being a 1 rather than a 0 is a contract this layer inherits rather than redesigns.
    """
    run_cli(repo, "init")
    assert run_cli(repo, "loops")[0] == NOTHING

    # `task add --needs` refuses an unknown id (2ee73119e); --allow-unknown-needs names the
    # not-yet-added B, so the second add seeds the edge back and the cycle exists.
    run_cli(
        repo, "task", "add", "A", "--title", "A fixture", "--needs", "B", "--allow-unknown-needs"
    )
    run_cli(repo, "task", "add", "B", "--title", "B fixture", "--needs", "A")
    assert run_cli(repo, "loops")[0] == FAIL
