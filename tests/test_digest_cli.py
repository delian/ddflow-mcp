"""OD-cli: what `ddflow digest` and the status line tell the operator: only what a person must answer,
how long the oldest has waited, and with `--ask` the exact question to put to them."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _templates import installed_project
from conftest import run_cli

from ddflow.api.reporting import digest as DG
from ddflow.infra.log import EventLog
from ddflow.services.digest import render as R

DECISION = "decision:D-one"


@pytest.fixture
def proj(repo):
    """One entry for the operator (a proposed decision) and one a lead can act on (a finished phase)."""
    installed_project(repo)
    for args in (
        ("decision", "add", "--id", "D-one", "--title", "Use one queue", "--decision", "One queue.",
         "--status", "proposed"),
        ("phase", "add", "P9", "--title", "nine"),
        ("task", "add", "T9", "--phase", "P9", "--title", "t", "--globs", "t.py"),
    ):  # fmt: skip
        code, out, err = run_cli(repo, *args)
        assert code == 0, out + err
    EventLog(repo, "bot").append("item.completed", "T9", {"gates": {}})
    return repo


def _digest(repo, *args):
    return run_cli(repo, "digest", *args)


# --- who it is for ---------------------------------------------------------------------------------


def test_by_default_only_what_a_person_must_answer_is_listed(proj):
    code, out, err = _digest(proj)
    assert code == 0, err
    assert DECISION in out and "phase_close:P9" not in out
    assert "1 waiting for you" in out and "1 more for a lead" in out and "--all" in out


def test_all_lists_what_a_lead_can_do_as_well(proj):
    code, out, _e = _digest(proj, "--all")
    assert code == 0 and DECISION in out and "phase_close:P9" in out
    assert out.startswith("# 1 waiting for you"), "a lead's work is not the operator's"


def test_the_machine_view_is_the_same_rows(proj):
    code, out, _e = run_cli(proj, "--json", "digest", "--queue")
    data = json.loads(out)
    assert code == 0 and [e["id"] for e in data["entries"]] == [DECISION]
    assert (data["operator"], data["lead"]) == (1, 1) and data["headline"].startswith("1 waiting")
    assert "text" not in data  # the same facts once
    every = json.loads(run_cli(proj, "--json", "digest", "--all")[1])["entries"]
    assert {e["id"] for e in every} == {DECISION, "phase_close:P9"}


def test_nothing_waiting_is_said_and_is_no_success(repo):
    installed_project(repo)
    code, out, err = _digest(repo, "--queue")
    assert code == 2 and "nothing waits for you" in out + err


def test_an_empty_queue_still_names_what_it_cannot_see(repo):
    installed_project(repo)
    code, out, err = _digest(repo, "--queue")
    assert code == 2 and "health was not checked" in out + err


# --- the question ----------------------------------------------------------------------------------


def _payload(text: str) -> dict:
    return json.loads(text[text.index("{") : text.rindex("}") + 1])


def test_ask_prints_the_question_to_put_to_the_operator(proj):
    code, out, err = _digest(proj, "--ask", DECISION)
    assert code == 0, err
    (q,) = _payload(out)["questions"]
    assert "Use one queue" in q["question"] and DECISION in q["question"]
    labels = [o["label"] for o in q["options"]]
    assert labels[0] == R.TAKE_DEFAULT and 2 <= len(labels) <= 4 and not q["multiSelect"]
    assert "accept it as written" in q["options"][0]["description"]
    assert len(q["header"]) <= 12
    assert "ddflow decision show D-one" in out  # how the lead records it


def test_the_question_does_not_change_while_it_waits(proj, monkeypatch):
    """It is compared with what the person was shown, so it carries a date and no running age."""
    first = DG.digest_queue(proj, ask=DECISION).data["input"]
    now = DG.CLOCK.wall()
    monkeypatch.setattr(DG, "CLOCK", type("Later", (), {"wall": staticmethod(lambda: now + 9e5)}))
    assert DG.digest_queue(proj, ask=DECISION).data["input"] == first


def test_a_waiting_question_is_asked_with_its_own_payload(proj):
    """An agent's question is attested against its own words: a second wording could not be."""
    asked = ("approvals", "question", "Tea?", "--option", "yes", "--option", "no")
    assert run_cli(proj, *asked, agent="bot")[0] == 0
    (entry,) = [e for e in DG.digest_queue(proj).data["entries"] if e["kind"] == "question"]
    ask_id = entry["id"].partition(":")[2]
    theirs = json.loads(run_cli(proj, "--json", "approvals", "ask", ask_id)[1])["input"]
    assert DG.digest_queue(proj, ask=entry["id"]).data["input"] == theirs


def test_what_a_lead_can_do_is_not_put_to_the_operator(proj):
    code, _out, err = _digest(proj, "--ask", "phase_close:P9")
    assert code == 3 and "lead" in err


def test_the_machine_view_of_a_question_is_the_dialogs_input(proj):
    data = json.loads(run_cli(proj, "--json", "digest", "--ask", DECISION)[1])
    assert data["id"] == DECISION and data["input"]["questions"][0]["options"]


def test_an_id_that_is_not_there_is_named(proj):
    code, out, err = _digest(proj, "--ask", "decision:D-none")
    assert code == 2 and "decision:D-none" in out + err


def test_asking_writes_nothing(proj):
    before = len(EventLog(proj, "probe").read_all())
    assert _digest(proj, "--ask", DECISION)[0] == 0
    assert len(EventLog(proj, "probe").read_all()) == before


# --- the status line -------------------------------------------------------------------------------


def test_status_says_how_many_wait_and_the_oldest(proj):
    code, out, err = run_cli(proj, "status")
    assert code == 0, err
    assert "1 waiting for you (oldest " in out and DECISION in out and "`ddflow digest`" in out
    data = json.loads(run_cli(proj, "--json", "status")[1])["operator_queue"]
    assert (data["waiting"], data["oldest"]) == (1, DECISION) and data["oldest_age_s"] >= 0


def test_status_is_silent_when_nothing_waits(repo):
    installed_project(repo)
    assert "waiting for you" not in run_cli(repo, "status")[1]
    assert "operator_queue" not in json.loads(run_cli(repo, "--json", "status")[1])


@pytest.mark.parametrize(
    ("seconds", "said"),
    [(0, "under a minute"), (59, "under a minute"), (60, "1m"), (3599, "59m"), (3600, "1h"),
     (9000, "2h 30m"), (86400, "1d"), (93600, "1d 2h"), (1_225_020, "14d 4h")],
)  # fmt: skip
def test_an_age_is_said_in_words(seconds, said):
    assert R.age(seconds) == said
