"""B1af15cdf54: `ddflow stop` pauses what the agent holds and lands nothing, whatever the gates
say. A lane had parked its item on two pending approvals, with two reviewer gates passed on
older trees, called `stop` to leave, and the item was merged and completed (twice in one
night). Stop has no landing left and no setting for one (operator Qaf8ca303aa, Q300e1cbabd):
each row names what the item owes and the calls that land it."""

from __future__ import annotations

import inspect
import json
import re
import shlex

import pytest
from conftest import run_cli
from test_stop_protocol import AGENT, NOTE, ROOT, _as, _git, _item, _kinds
from test_stop_protocol_stop import _claimed_legacy, _ready_to_land, _stop, _tool

from ddflow.api import lifecycle as A
from ddflow.api.lifecycle import leaving as P
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon

STALE = "passed on a different tree"


def _not_landed(repo, tree, item="T1") -> None:
    it = _item(repo, item)
    assert it.state == "open" and not it.merged_sha and it.lease is None
    assert tree.is_dir() and not (repo / "a.py").exists()
    assert "item.completed" not in _kinds(repo, item)
    assert "worktree.merged" not in _kinds(repo, item)


def _stale_review(repo, item="T1"):
    """Ready to land, then the reviewed file changes and every gate but the two reviews is
    recorded again: what `complete --check` calls "passed on a different tree"."""
    tree = _ready_to_land(repo, item)
    (tree / "a.py").write_text("x = 1\n\n\ndef new_behaviour():\n    return 2\n")
    _git(tree, "commit", "-qam", "a change after the review")
    code, out, err = run_cli(repo, "--json", "gate", "status", item)
    assert code == 0, out + err
    for gate in json.loads(out)["pipeline"]:
        if gate not in ("rubber_duck", "critic", "merge"):
            args = ["--outcome", "passed", "--evidence", f"{gate} again"]
            assert run_cli(repo, "gate", "record", item, gate, *args)[0] == 0
    code, out, err = _as(repo, AGENT, "complete", item, "--check", "--model", "claude-opus-5")
    assert STALE in out + err, out + err  # the fixture is the incident's state
    return tree


def _ask(repo, *argv) -> str:
    code, out, err = _as(repo, AGENT, "--json", "approvals", *argv)
    assert code == 0, out + err
    return json.loads(out)["id"]


def _ask_left_over(repo) -> str:
    """A skip request filed while the critic had failed, still waiting now that it passed (none can
    be filed over a passed gate, B71a2c96488)."""
    log = EventLog(repo, AGENT)
    canon = Canon(
        verb="gate.skip.failed_review", agent=AGENT, item="T1", target="critic", state="then"
    )
    st = fold(log.read_all(), strict=False)
    return R.file(log, Config.load(repo), st, canon, reason="one more round").id


def test_stop_lands_nothing_when_every_gate_has_passed(repo):
    tree = _ready_to_land(repo)
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and body["completed"] == [] and body["parked"] == []
    row = body["actions"][0]
    assert "lands nothing" in row["why"]
    assert "ddflow claim T1" in row["why"] and "ddflow gate status T1" in row["why"]
    assert row["owed"] == ["merge"] and row["continuation"]["item"] == "T1"
    _not_landed(repo, tree)


def test_stop_over_mcp_lands_nothing_either(repo):
    tree = _ready_to_land(repo)
    body = _tool(repo, "ddflow_stop")
    assert body["paused"] == ["T1"] and body["completed"] == []
    _not_landed(repo, tree)


def test_stop_pauses_the_incidents_item_and_names_what_it_owes(repo):
    """Two reviewer gates passed on an older tree and an approval pending: the row names the
    approval first, and nothing is merged or completed."""
    tree = _stale_review(repo)
    ask = _ask_left_over(repo)
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and body["completed"] == []
    assert body["actions"][0]["owed"][0] == f"approval {ask}"
    _not_landed(repo, tree)
    assert f"approval {ask}" in _item(repo).paused["owed"]


def test_stop_pauses_an_item_with_an_open_question_and_names_it(repo):
    tree = _ready_to_land(repo)
    ask = _ask(repo, "question", "land it or hold it?", "--item", "T1", "--key", "k1")
    code, out, err = _as(repo, AGENT, "stop")
    assert code == 0, out + err
    assert f"owed: approval {ask}" in out
    _not_landed(repo, tree)


def test_stop_with_a_note_pauses_and_keeps_the_note(repo):
    """The second sighting: `ddflow stop --note "..."` was called for a pause."""
    tree = _ready_to_land(repo)
    code, body, err = _stop(repo, "--note", NOTE)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and body["completed"] == []
    _not_landed(repo, tree)
    assert NOTE in _item(repo).paused["note"]


def test_stop_cannot_land_there_is_no_route_and_no_setting():
    """Nothing in `stop` can reach a landing: it imports neither `merge` nor `complete`, takes
    no author model, and no knob turns a landing on."""
    assert not hasattr(P, "merge") and not hasattr(P, "complete")
    assert "model" not in inspect.signature(A.stop).parameters
    assert not hasattr(Config().lease, "stop_lands")
    code, out, err = run_cli(ROOT, "stop", "--help")
    assert code == 0 and "--model" not in out + err


@pytest.mark.parametrize(
    "path",
    [
        "ddflow/templates/drivers/implement-phase.md",
        "docs/ddflow/drivers/implement-phase.md",
        "ddflow/templates/prompts/help/manual.md",
    ],
)
def test_the_driver_says_stop_lands_nothing_and_what_does(path):
    text = " ".join((ROOT / path).read_text().replace("*", "").split())
    assert "lands nothing" in text and "merges and completes what" not in text
    at = text.index("lands nothing")
    near = text[max(0, at - 400) : at + 400]
    assert "ddflow resolve" in near  # the contested exception
    # What lands is whatever the gates name next: no recipe that fits one flow or kind only.
    sentence = text[at : at + 230]
    assert re.search(r"gate[ _]status", sentence) and "complete" not in sentence, sentence
    raw = (ROOT / path).read_text().replace("*", "")
    at = re.search(r"lands\s+nothing", raw).start()
    split = re.search(r"`ddflow\n", raw[max(0, at - 400) : at + 400])
    assert not split, "a command split across two lines is no code span"


def test_an_automatic_stop_names_what_the_item_owes_too(repo):
    _ready_to_land(repo)
    code, body, err = _stop(repo, "--auto")
    assert code == 0, (body, err)
    row = body["actions"][0]
    assert row["owed"] == ["merge"] and row["continuation"]["item"] == "T1"


def test_the_commands_in_the_pause_reason_quote_a_legacy_item_id(repo):
    """An id only an older log can hold (B3c5a0dc18d) must not become shell text."""
    unsafe = "X; printf injected; #"
    _claimed_legacy(repo, unsafe)
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    why = body["actions"][0]["why"]
    assert f"ddflow claim {shlex.quote(unsafe)}" in why
    assert f"ddflow gate status {shlex.quote(unsafe)}" in why
    assert f"claim {unsafe}" not in why


def test_the_plain_output_says_when_the_work_was_not_committed(repo):
    """Work a pause could not save stays in the tree, and the text a person reads says so."""
    tree = _ready_to_land(repo)
    (tree / ".git").write_text("gitdir: /nowhere\n")
    code, out, err = _as(repo, AGENT, "stop")
    assert code == 0, (out, err)
    assert "paused T1" in out and "NOT committed: " in out and "could not read" in out


def test_a_saved_pause_prints_no_warning(repo):
    _ready_to_land(repo)
    code, out, err = _as(repo, AGENT, "stop")
    assert code == 0 and "NOT committed" not in out, (out, err)


def test_a_phase_is_not_told_to_merge(repo):
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "phase", "add", "P1", "--title", "p")[0] == 0
    assert _as(repo, AGENT, "claim", "P1", "--no-worktree")[0] == 0
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["P1"] and "merge" not in body["actions"][0]["why"]


def test_the_command_list_says_stop_lands_nothing():
    """`ddflow stop --help` prints options only; the command list carries the sentence."""
    code, out, err = run_cli(ROOT, "--help")
    assert code == 0, err
    row = re.search(r"\n {4}stop .*(?:\n {5,}.*)*", out)  # the row and its wrapped lines only
    assert row and "lands nothing" in " ".join(row[0].split()), row
