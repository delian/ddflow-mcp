"""MTD-family-route: `tools/call` of a family tool runs its member (the engine side of
MTD-family-schema's `family_schema.route`)."""

from __future__ import annotations

import itertools
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.services import orphan_suites
from ddflow.surfaces.mcp import Server


def _result(repo, tool, **args):
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
    )
    return reply["result"]


def _call(repo, tool, **args):
    result = _result(repo, tool, **args)
    return result["content"][0]["text"], bool(result.get("isError"))


@pytest.fixture
def inited(repo):
    run_cli(repo, "init")
    return repo


def test_a_family_call_runs_the_member_and_gives_the_flat_answer(inited):
    fam, fam_err = _call(inited, "ddflow_gate", action="list")
    flat, flat_err = _call(inited, "ddflow_gate_list")
    assert (fam, fam_err) == (flat, flat_err)
    assert not fam_err


def test_a_missing_required_argument_names_the_action(inited):
    text, err = _call(inited, "ddflow_gate", action="record")
    assert err
    assert "ddflow_gate action=record" in text
    assert "missing required argument(s)" in text


def test_an_argument_of_another_action_is_unknown_for_this_one(inited):
    text, err = _call(inited, "ddflow_gate", action="list", gate="critic", bogus="x")
    assert err
    assert "ddflow_gate action=list" in text
    assert "bogus" in text


def test_an_unknown_or_missing_action_is_an_error_naming_the_actions(inited):
    text, err = _call(inited, "ddflow_gate", action="frobnicate")
    assert err and "frobnicate" in text and "record" in text
    text, err = _call(inited, "ddflow_gate")
    assert err and "action" in text and "record" in text


@pytest.fixture
def busy_host(monkeypatch):
    """doctor lists the test runs of the whole machine: here another one at every look, as when other
    lanes start and end theirs (B-mcp-family-route-test-reads-other-lanes-suites)."""
    looks = itertools.count()
    monkeypatch.setattr(orphan_suites, "notes", lambda _=(): [f"another lane's run {next(looks)}"])


def test_the_legacy_names_and_the_self_named_tools_still_answer_as_before(
    inited, busy_host, monkeypatch
):
    noted = [_call(inited, "ddflow_doctor") for _ in range(2)]
    assert noted[0] != noted[1], "such a note does reach the answer, so it has to be left out"
    monkeypatch.setattr(orphan_suites, "notes", lambda _=(): [])
    text, err = _call(inited, "ddflow_doctor")
    assert not err
    text2, err2 = _call(inited, "ddflow_doctor", action="check")
    assert not err2
    assert text2 == text
    assert _call(inited, "ddflow_gate_list")[1] is False


def test_a_members_own_action_argument_goes_through_op(inited):
    text, err = _call(inited, "ddflow_gate", action="ci", op="status")
    flat, flat_err = _call(inited, "ddflow_ci", action="status")
    assert (text, err) == (flat, flat_err)


def test_a_non_string_action_is_an_error(inited):
    text, err = _call(inited, "ddflow_gate", action=3)
    assert err and "must be one of" in text


@pytest.mark.parametrize(
    ("name", "args", "offloaded"),
    [
        ("ddflow_gate", {"action": "run"}, True),
        ("ddflow_gate", {"action": "verify"}, True),
        ("ddflow_gate", {"action": "ci"}, True),
        ("ddflow_reviewers", {"action": "review"}, True),
        ("ddflow_lease", {"action": "wait"}, True),
        ("ddflow_doctor", {"action": "verify"}, True),
        ("ddflow_gate", {"action": "list"}, False),
        ("ddflow_gate", {"action": 3}, False),
        ("ddflow_gate", {}, False),
        ("ddflow_gate_run", {}, True),
        ("ddflow_brief", {}, False),
    ],
)
def test_a_family_call_to_a_long_member_runs_in_a_worker(name, args, offloaded):
    from ddflow.surfaces.mcp import _offloaded

    msg = {"method": "tools/call", "id": 1, "params": {"name": name, "arguments": args}}
    assert _offloaded(msg) is offloaded


@pytest.fixture
def old_spelling(monkeypatch):
    from ddflow.surfaces.registry import Alias
    from ddflow.surfaces.tools import TOOLS

    alias = Alias("argument", "since_date", "since", "0.2.3")
    monkeypatch.setitem(TOOLS["ddflow_gate_list"], "arg_aliases", {"since_date": alias})


def test_an_old_argument_spelling_works_through_a_family_call(inited, old_spelling):
    text, err = _call(inited, "ddflow_gate", action="list", refuted=True, since_date="2020-01-01")
    flat, flat_err = _call(inited, "ddflow_gate_list", refuted=True, since="2020-01-01")
    assert (text, err) == (flat, flat_err)


def test_a_clash_between_spellings_names_the_action(inited, old_spelling):
    text, err = _call(inited, "ddflow_gate", action="list", since="a", since_date="b")
    assert err
    assert text.startswith("ddflow_gate action=list: bad arguments: ")
    assert "since_date" in text


def test_ddflow_workflow_without_an_action_is_the_legacy_tool(inited):
    text, err = _call(inited, "ddflow_workflow")
    assert not err
    assert (text, err) == _call(inited, "ddflow_workflow", action="show")


def test_a_required_argument_given_only_under_its_old_spelling_is_given(inited, monkeypatch):
    from ddflow.surfaces.registry import Alias
    from ddflow.surfaces.tools import TOOLS

    spec = TOOLS["ddflow_gate_status"]
    props = dict(spec["properties"])
    assert props["id"][2]
    monkeypatch.setitem(spec, "arg_aliases", {"item": Alias("argument", "item", "id", "0.2.3")})
    fam = _call(inited, "ddflow_gate", action="status", item="T-none")
    assert "missing required" not in fam[0]
    assert fam == _call(inited, "ddflow_gate_status", item="T-none")


def test_an_argument_another_action_advertises_is_not_unknown(inited):
    # B34e7a7001f: the family union advertises `sources` (a recall argument), so a call that
    # sends it to `action=similar` is not refused as "unknown argument: sources".
    result = _result(inited, "ddflow_memory", action="similar", text="x", sources="decisions")
    text = "\n".join(block["text"] for block in result["content"])
    assert not result.get("isError") and "unknown argument" not in text, text
    # Be5b960e9fa: compatibility must not turn back into a silent drop.
    assert "`sources`" in text and "not read" in text and "recall" in text, text


def test_bug_fixed_takes_the_no_task_argument_the_family_advertises(inited):
    # Bab813498a3: `no_task` is a `bug found` argument the `ddflow_bug` family union
    # advertises, so a call that sends it to `action=fixed` routes to the member rather
    # than being refused as "unknown argument: no_task" (the member ignores it; `fixed`
    # files no task). The refusal was already removed by 46f383622 (B34e7a7001f): the
    # family routing now knows every argument ANY action advertises.
    from ddflow.surfaces.tools import family_schema

    routed = family_schema.route(
        "ddflow_bug", {"action": "fixed", "id": "B-no-such", "no_task": True}
    )
    # On the unfixed router this is the refusal "unknown argument(s): no_task", a string.
    assert not isinstance(routed, str), routed
    assert routed.tool == "ddflow_bug_fixed"
    # End to end: the routed call reaches the member's own answer, never an
    # unknown-argument error, under the family tool name the schema advertises no_task.
    result = _result(inited, "ddflow_bug", action="fixed", id="B-no-such", no_task=True)
    text = "\n".join(block["text"] for block in result["content"])
    assert "unknown argument" not in text
    # Be5b960e9fa: the ignored argument must be named even when the member also fails.
    assert "`no_task`" in text and "not read" in text and "found" in text, text
