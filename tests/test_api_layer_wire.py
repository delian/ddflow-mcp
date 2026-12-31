"""The application layer: wire-shape parity between the CLI and MCP surfaces.

Split from tests/test_api_layer.py (rule r-small-files); helpers live in api_layer_support.py.

Slow tier (Bae3366fc63): a case per migrated tool, each a CLI start, is too dear for every selected
ci. The one check no import closure reaches, a typed tool without its wire-shape row, runs always
through tests/test_wire_shape_rows_always.py; these cases run when a change reaches them and in
every whole-suite run.
"""

from __future__ import annotations

import re
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from api_layer_support import (
    FAIL,
    MIGRATED_WIRE_SHAPES,
    NOTHING,
    TEXT_BODIED,
    WRITES_NOT_COMPARABLE,
    _differing_paths,
    _surfaces_agree,
)
from conftest import run_cli

from ddflow.surfaces.mcp import TOOLS
from tests import fake_systemd_support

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


def _seed(repo: Path) -> None:
    """The records every wire case reads, written through the real CLI."""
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


def _seeded_repo(repo: Path, template: Path) -> None:
    """Make ``repo`` the seeded repository. The first case seeds its own and keeps a copy at
    ``template``; later cases copy that back, so the eight CLI starts of the setup are paid once
    per worker and not once per tool (Bae3366fc63). Every case still gets a tree of its own."""
    if template.is_dir():
        shutil.rmtree(repo)
        shutil.copytree(template, repo, symlinks=True)
    else:
        _seed(repo)
        shutil.copytree(repo, template, symlinks=True)


@pytest.fixture(scope="module")
def seed_template(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("wire-seed") / "proj"


@pytest.mark.parametrize("tool", sorted(MIGRATED_WIRE_SHAPES))
def test_a_migrated_tool_reproduces_its_CLI_json_exactly(
    repo, seed_template, tool, tmp_path, monkeypatch
):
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

    _seeded_repo(repo, seed_template)
    scope_name = "ddflow-ci-wire-fixture"
    if tool == "ddflow_doctor":
        # Both calls must see the same suite scope even while other lanes run CI.
        _, taken = fake_systemd_support.install(tmp_path, monkeypatch)
        taken.write_text(scope_name, encoding="utf-8")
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
    asked_at = time.time()  # before the CLI reads its clock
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
    # Both clock readings lie inside this measured window, so the MCP call's can be ahead of
    # the CLI's by no more than it: a loaded host widens it and nothing else does.
    apart_s = time.time() - asked_at

    if tool in TEXT_BODIED:
        # Document against document: the trailing newline `print` adds and one bounded clock
        # reading (doctor's shard age) are the only permitted differences.
        _same_document(tool, cli_out, text)
        if tool == "ddflow_doctor":
            assert f"{scope_name}.scope is still loaded" in text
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
    assert _surfaces_agree(tool, from_mcp, from_cli, apart_s), (
        f"{tool}: the surfaces disagree at {_differing_paths(tool, from_mcp, from_cli, apart_s)}"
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


_T0 = 1795787649  # one clock reading; the bodies below are dispatch plans made around it


def _plan(deadline, item="T1", budget=8, printed=None):
    """A dispatch body with one fill action: its deadline under the key, in the action's
    own question, and in the body text as the product renders it (``printed`` makes the
    two texts print another number than the field holds)."""
    body = {
        "schema": "dispatch@2",
        "starts": [],
        "moves": [],
        "chains": {"chains": []},
        "actions": [
            {
                "id": f"fill:{item}",
                "verb": "fill",
                "item": item,
                "owner": "a",
                "deadline_at": deadline,
                "attempt_budget": budget,
                "mode": "ask",
                "next_call": {"cli": f"ddflow claim {item}"},
            }
        ],
    }
    shown = deadline if printed is None else printed
    body["actions"][0]["question"] = f"Fill {item} manually before {shown}: ddflow claim {item}."
    body["text"] = (
        f"fill {item} [owner a; deadline {shown}; budget {budget}; mode ask]: ddflow claim {item}"
    )
    return body


def _plans_agree(later, earlier, apart_s=2):
    return _surfaces_agree("ddflow_dispatch", later, earlier, apart_s)


def test_a_digest_that_begins_a_second_later_is_not_a_disagreement():
    """B-digest-wire-test-crosses-a-second: `since` is the clock of the call less one day. It is read
    on one clock, by no more than the calls were apart; every other difference stays one."""
    body = lambda since, n=1: {"schema": "digest@1", "since": since, "next": [f"T{n}"]}  # noqa: E731
    late, early = "2026-12-30T17:35:27Z", "2026-12-30T17:35:26Z"
    agree = lambda a, b, apart: _surfaces_agree("ddflow_digest", a, b, apart)  # noqa: E731
    assert agree(body(late), body(early), 0.4)
    assert not agree(body(early), body(late), 0.4), "the later call cannot begin earlier"
    assert not agree(body("2026-12-30T17:35:29Z"), body(early), 2), "further apart than the calls"
    assert not agree(body(late), body(early, n=2), 0.4), "another field"
    # written in another way, it is another answer: a number, a finer text, no time at all
    finer, spaced, no_date = (
        "2026-12-30T17:35:26.1Z",
        "2026-12-30 17:35:26Z",
        "2026-13-40T25:61:61Z",
    )
    for other in (1798652126, finer, spaced, no_date, "soon", None):
        assert not agree(body(late), body(other), 0.4) and not agree(body(other), body(early), 0.4)


def test_a_dispatch_deadline_read_a_second_apart_is_not_a_disagreement():
    """B4a595b2f2d: an action's `deadline_at` is the clock of each call plus the lease TTL,
    and the same number is printed in the body's `text` (and in an unavailable action's
    `question`). The CLI and the MCP call are made one after the other, so about half the
    runs gave two numbers. The earlier body is read on the later one's clock, by no more
    than the calls were MEASURED apart: the TTL is still compared, every other field and
    character still counts, and a failure names the path that differs."""
    t0, plan, agree = _T0, _plan, _plans_agree
    # (later call, earlier call): the later reading is ahead by at most the measured gap
    assert agree(plan(t0 + 1), plan(t0)), "one second apart, text included"
    assert agree(plan(t0 + 2), plan(t0)), "as far apart as the calls were"
    assert agree(plan(t0), plan(t0)), "the same second"
    assert _differing_paths("ddflow_dispatch", plan(t0 + 1), plan(t0), 2) == []
    assert not agree(plan(t0 + 3), plan(t0)), "further apart than the calls were"
    # whole-second readings straddle a second however close the calls: 0.4 s allows one tick
    assert agree(plan(t0 + 1), plan(t0), apart_s=0.4) and agree(plan(t0 + 9), plan(t0), apart_s=8.2)
    assert not agree(plan(t0 + 2), plan(t0), apart_s=0.4), "but not two"

    # row by row, never by value: an operator question's deadline is FIXED (its approval's
    # expiry), so it is compared as it stands even when it equals the earlier reading, in
    # the field and in the text
    def two(work, fixed=t0, printed_fixed=None, printed_work=None):
        body = plan(work, printed=printed_work)
        body["actions"].append(
            {
                "id": "question:Q1",
                "verb": "question",
                "item": "T9",
                "owner": "operator",
                "deadline_at": fixed,
                "attempt_budget": 0,
                "mode": "ask",
                "next_call": {"cli": "ddflow approvals"},
                "approval": {"id": "Q1", "expires_at": "2026-11-27T13:14:09Z"},
            }
        )
        shown = fixed if printed_fixed is None else printed_fixed
        body["text"] += (
            f"\nquestion T9 [owner operator; deadline {shown}; budget 0; mode ask]: ddflow approvals"
        )
        return body

    assert agree(two(t0 + 1), two(t0)), "the work action moved, the fixed one did not"
    assert not agree(two(t0 + 1, fixed=t0 + 1), two(t0)), "a fixed deadline one second off"
    assert _differing_paths("ddflow_dispatch", two(t0 + 1, fixed=t0 + 1), two(t0), 2)[0] == (
        f"$.actions[1].deadline_at: {t0 + 1} != {t0}"
    )
    assert not agree(two(t0 + 1, printed_fixed=t0 + 1), two(t0)), "printed one second off"
    assert not agree(two(t0 + 1, printed_fixed=t0 - 1), two(t0)), "the fixed text still counts"
    # an allowance one row earned is not spent on another row's text: the work field moved
    # but the later text still prints the earlier reading for it, and prints the later one
    # on the fixed row's line (roborev 5620)
    crossed = two(t0 + 1, printed_fixed=t0 + 1, printed_work=t0)
    assert not agree(crossed, two(t0)), "another row's text"
    assert not agree(plan(t0), plan(t0 + 1)), "the EARLIER call cannot be ahead"
    assert not agree(plan(t0 + 1), plan(t0), apart_s=0), "no gap measured, none allowed"
    assert not _surfaces_agree("ddflow_dispatch", plan(t0 + 1), plan(t0)), "0 is the default"


def test_a_dispatch_deadline_that_is_wrong_still_disagrees():
    """The other half of B4a595b2f2d's fix: reading two bodies on one clock must not hide a
    deadline that is wrong, in the field or in the text that prints it."""
    t0, plan, agree = _T0, _plan, _plans_agree
    # The FIELD is compared, not only the text that prints it: every case below prints the
    # same deadline in both bodies and differs in `deadline_at` alone -- another TTL (30 s,
    # 3300 s), a dropped TTL, another unit, no value, another type.
    for wrong in (t0 + 30, t0 + 3300, t0 - 30, 0, t0 * 1000, None, str(t0), float(t0 + 1)):
        only_field = plan(wrong, printed=t0)
        assert not agree(only_field, plan(t0)), wrong
        assert not agree(plan(t0), only_field), wrong
        assert _differing_paths("ddflow_dispatch", only_field, plan(t0), 2) == [
            f"$.actions[0].deadline_at: {wrong!r} != {t0!r}"
        ]
    # and the text is compared, not only the field: one reading in the field, another printed
    # (the field EQUAL in both bodies, so only the print can make them differ; then moved)
    for off in (5, -5):
        assert not agree(plan(t0, printed=t0 + off), plan(t0)), "printed alone, same field"
        assert not agree(plan(t0), plan(t0, printed=t0 + off)), "printed alone, same field"
    assert not agree(plan(t0, "T2"), plan(t0)), "another item, same reading"
    # a row string that does not print the deadline is never aligned, even when it differs
    # by exactly the two readings: the next call, the item
    for where in ("next_call", "item"):
        later, earlier = plan(t0 + 1), plan(t0)
        if where == "item":
            later["actions"][0]["item"], earlier["actions"][0]["item"] = f"T{t0 + 1}", f"T{t0}"
        else:
            later["actions"][0]["next_call"] = {"cli": f"ddflow claim T1 --not-before {t0 + 1}"}
            earlier["actions"][0]["next_call"] = {"cli": f"ddflow claim T1 --not-before {t0}"}
        assert not agree(later, earlier), where
    assert not agree(plan(t0 + 1, printed=t0 + 5), plan(t0)), "text of another reading"
    assert not agree(plan(t0 + 1), plan(t0, printed=t0 - 5)), "text of another reading"
    # everything else still counts, in the structure and in the text
    assert not agree(plan(t0 + 1, "T2"), plan(t0)), "another item"
    assert not agree(plan(t0 + 1, budget=7), plan(t0)), "another text"
    assert _differing_paths("ddflow_dispatch", plan(t0 + 1, budget=7), plan(t0), 2) == [
        "$.actions[0].attempt_budget: 7 != 8",
        "$.text: 'fill T1 [owner a; deadline 1795787650; budget 7; mode ask]: ddflow claim T1'"
        " != 'fill T1 [owner a; deadline 1795787650; budget 8; mode ask]: ddflow claim T1'",
    ]
    lost = plan(t0)
    lost["actions"] = []
    assert not agree(plan(t0 + 1), lost), "a missing action"
    assert not _surfaces_agree("ddflow_lanes", plan(t0 + 1), plan(t0), 2), "declared tools only"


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


def test_live_host_readings_cannot_make_the_resources_surfaces_disagree():
    """Bug B577ed97ae2: `ddflow_resources` reads the live host once per surface, so
    mem_available_pct moved in the last digit between the CLI and the MCP call. The readings
    are masked (keys and types kept); a real shape difference still fails."""
    one = {"schema": "resources@1", "mem_available_pct": 96.02, "level": "ok", "cpu_cores": 128.0}
    two = {"schema": "resources@1", "mem_available_pct": 96.03, "level": "busy", "cpu_cores": 128.0}
    assert _surfaces_agree("ddflow_resources", one, two)
    assert not _surfaces_agree("ddflow_resources", one, {**two, "cpu_cores": 64.0})
    assert not _surfaces_agree("ddflow_resources", one, {**two, "mem_available_pct": None})
    assert not _surfaces_agree(
        "ddflow_resources", one, {k: v for k, v in two.items() if k != "level"}
    )
