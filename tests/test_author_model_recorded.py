"""A model id in a model-id field is not a name (bug Bb3d708d706).

The committed log's name pass learns the LOCAL reviewers' service names and model strings, so
that neither leaks into review evidence (B8ef0d325ed). The same pass then ate the author model
of every completion written by a lane running on such a model: `item.completed.author_model`
became the literal `[REDACTED:name]`, `ddflow correct --field author_model` wrote the
placeholder back, and the question of a correction request showed the operator
`new : "[REDACTED:name]"`. Reviewer independence compares against that field, so it must be
true.

The fix is narrow: an event that DECLARES a value as a model id (the author model of a
completion, of a correction, or of a batch correction request) keeps that one value; and only
when it is a reviewer's MODEL string. Service names, paths, e-mail addresses and model strings
in any other event are redacted as before. Every value here is synthetic.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import state as _state

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.infra.log import EventLog
from ddflow.services import correct_batch as CB

NAME = "local-reviewer-a1b2"  # a service name only the ignored reviewers.toml holds
MODEL = "local-lab/Writer-Pro-0813"  # its model string: also what a lane on it authors as
MAIL = "someone@example.com"
PLACEHOLDER = "[REDACTED:name]"


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    (repo / ".ddflow" / "reviewers.toml").write_text(
        "[[reviewer]]\n"
        f'name = "{NAME}"\n'
        'kind = "openai"\n'
        'base_url = "http://127.0.0.1:8000/v1"\n'
        f'model = "{MODEL}"\n'
    )
    log = EventLog(repo, "carol")
    for rid in ("T1", "T2"):
        log.append("task.added", rid, {"title": f"task {rid}", "body": "b"})
    return repo


def _events(repo, kind):
    return [e for e in EventLog(repo).read_all() if e.kind == kind]


def test_the_author_model_of_a_completion_is_recorded_as_it_is(proj):
    """The regression test of Bb3d708d706."""
    EventLog(proj, "carol").append(
        "item.completed", "T1", {"kind": "task", "author_model": MODEL, "model_source": "flag"}
    )
    assert _events(proj, "item.completed")[-1].data["author_model"] == MODEL
    assert _state(proj).items["T1"].author_model == MODEL


def test_a_correction_can_write_the_model_and_its_reason_may_name_it(proj):
    log = EventLog(proj, "carol")
    log.append("item.completed", "T1", {"kind": "task", "author_model": "wrong"})
    code, out, err = run_cli(
        proj, "correct", "T1", "--field", "author_model", "--text", MODEL,
        "--reason", f"written by a lane on {MODEL}",
    )  # fmt: skip
    assert code == 0, (out, err)
    ev = _events(proj, "record.corrected")[-1]
    assert ev.data["fields"]["author_model"] == MODEL and MODEL in ev.data["reason"]
    assert _state(proj).items["T1"].author_model == MODEL


def test_the_question_of_a_batch_correction_shows_the_model_the_operator_approves(proj):
    log = EventLog(proj, "bob")
    rows = (
        CB.Row("task", "T1", "author_model", PLACEHOLDER),
        CB.Row("task", "T2", "author_model", MODEL + "-old"),
    )
    batch = CB.Batch("author_model", MODEL, rows, 300)
    filed = CB.file(log, Config.load(proj), _state(proj), "bob", batch, "the audit")
    row = asks_of(_state(proj))[filed.id]
    assert f'new     : "{MODEL}"' in row["text"], row["text"]
    assert CB.stored(row) == batch


def test_everything_else_in_such_an_event_is_redacted_as_before(proj):
    home = str(Path.home() / "private" / "notes.txt")
    EventLog(proj, "carol").append(
        "item.completed",
        "T1",
        {
            "kind": "task",
            "author_model": MODEL,
            "note": f"reviewed by {NAME}, see {home}, ask {MAIL}",
        },
    )
    data = _events(proj, "item.completed")[-1].data
    assert data["author_model"] == MODEL
    assert NAME not in data["note"] and PLACEHOLDER in data["note"], data["note"]
    assert str(Path.home()) not in data["note"] and MAIL not in data["note"], data["note"]


def test_a_service_name_is_not_a_model_id_whatever_field_holds_it(proj):
    EventLog(proj, "carol").append("item.completed", "T1", {"kind": "task", "author_model": NAME})
    assert _events(proj, "item.completed")[-1].data["author_model"] == PLACEHOLDER


def test_a_model_string_in_an_event_that_declares_no_model_id_is_still_redacted(proj):
    log = EventLog(proj, "carol")
    log.append(
        "gate.failed",
        "T1",
        {"gate": "critic", "reason": f"{MODEL} timed out", "evidence": {"model": MODEL}},
    )
    log.append("memory.recorded", "M1", {"text": f"the lab runs {MODEL}"})
    # A correction of ANOTHER field does not declare its text a model id.
    log.append(
        "record.corrected",
        "T1",
        {"kind": "task", "fields": {"body": MODEL}, "reason": "r", "digest_chars": 12,
         "min_chars": 8},
    )  # fmt: skip
    # Nor does an approval request of another command, even with a look-alike record.
    canon = {"verb": "gate.skip", "target": "author_model", "state": json.dumps({"new": MODEL})}
    log.append("ask.requested", "Q1", {"text": f"new : {MODEL}", "canon": json.dumps(canon)})
    shard = "".join(p.read_text() for p in (proj / ".ddflow" / "events").glob("carol*.jsonl"))
    for line in shard.splitlines():
        ev = json.loads(line)
        if ev["kind"] == "gate.failed":
            assert MODEL not in json.dumps(ev["data"])
        if ev["kind"] == "memory.recorded":
            assert MODEL not in ev["data"]["text"]
        if ev["kind"] == "record.corrected":
            assert ev["data"]["fields"]["body"] == PLACEHOLDER
        if ev["kind"] == "ask.requested":
            assert MODEL not in ev["data"]["text"]


def test_a_model_string_that_is_also_a_service_name_stays_a_name(proj):
    """Two local reviewers, the model of one named like the other: the name wins."""
    (proj / ".ddflow" / "reviewers.toml").write_text(
        "[[reviewer]]\n"
        f'name = "{NAME}"\n'
        'kind = "openai"\n'
        'base_url = "http://127.0.0.1:8000/v1"\n'
        f'model = "{MODEL}"\n'
        "[[reviewer]]\n"
        'name = "second-reviewer"\n'
        'kind = "openai"\n'
        'base_url = "http://127.0.0.1:8001/v1"\n'
        f'model = "{NAME}"\n'
    )
    log = EventLog(proj, "carol")
    log.append("item.completed", "T1", {"kind": "task", "author_model": NAME, "note": NAME})
    log.append("item.completed", "T2", {"kind": "task", "author_model": MODEL})
    first, second = _events(proj, "item.completed")[-2:]
    assert first.data["author_model"] == PLACEHOLDER and NAME not in first.data["note"]
    assert second.data["author_model"] == MODEL, "a model id that is nobody's name stays"


def test_the_author_model_of_a_pull_request_is_recorded_as_it_is(proj):
    """PR flow completes an item from `pr.opened.author_model`: the same field, the same fix."""
    EventLog(proj, "carol").append(
        "pr.opened", "T1", {"number": 7, "url": "u", "branch": "b", "author_model": MODEL}
    )
    assert _events(proj, "pr.opened")[-1].data["author_model"] == MODEL
    assert _state(proj).items["T1"].pr.author_model == MODEL


def test_a_claim_that_records_its_model_keeps_it_and_an_odd_request_does_not_stop_a_write(proj):
    log = EventLog(proj, "carol")
    log.append("lease.acquired", "T1", {"holder": "carol", "model": MODEL, "note": NAME})
    data = _events(proj, "lease.acquired")[-1].data
    assert data["model"] == MODEL and NAME not in data["note"]
    # Rows of another shape (objects): nothing is declared, and the event is still written.
    state = {"new": MODEL, "rows": [{"kind": "task", "id": "T1", "old": "m", "x": 1}]}
    canon = {"verb": "record.correct", "target": "author_model", "state": json.dumps(state)}
    log.append("ask.requested", "Q2", {"text": "odd", "canon": json.dumps(canon)})
    assert _events(proj, "ask.requested")[-1].subject == "Q2"


def test_the_comparison_is_case_blind_as_the_name_pass_is(proj):
    log = EventLog(proj, "carol")
    log.append("item.completed", "T1", {"kind": "task", "author_model": MODEL.lower()})
    assert _events(proj, "item.completed")[-1].data["author_model"] == MODEL.lower()
    # ... in both directions: a service name in another case is still a name.
    log.append("item.completed", "T2", {"kind": "task", "author_model": NAME.upper()})
    assert _events(proj, "item.completed")[-1].data["author_model"] == PLACEHOLDER


def test_a_model_id_that_contains_another_model_id_is_kept_whole(proj):
    short = MODEL.rsplit("-", 1)[0]  # local-lab/Writer-Pro, a model of its own
    (proj / ".ddflow" / "reviewers.toml").write_text(
        "".join(
            "[[reviewer]]\n"
            f'name = "{name}"\n'
            'kind = "openai"\n'
            'base_url = "http://127.0.0.1:8000/v1"\n'
            f'model = "{model}"\n'
            for name, model in ((NAME, MODEL), ("second-reviewer", short))
        )
    )
    log = EventLog(proj, "carol")
    log.append("item.completed", "T1", {"kind": "task", "author_model": MODEL})
    assert _events(proj, "item.completed")[-1].data["author_model"] == MODEL
    batch = CB.Batch("author_model", MODEL, (CB.Row("task", "T2", "author_model", "x"),), 300)
    filed = CB.file(EventLog(proj, "bob"), Config.load(proj), _state(proj), "bob", batch, "audit")
    assert f'new     : "{MODEL}"' in asks_of(_state(proj))[filed.id]["text"]
    # The shorter model on its own, in an event that declares nothing, is still redacted.
    log.append("memory.recorded", "M9", {"text": f"runs {short} today"})
    assert short not in _events(proj, "memory.recorded")[-1].data["text"]


def test_a_dated_or_qualified_form_of_a_configured_model_is_kept_whole(proj):
    log = EventLog(proj, "carol")
    for rid, longer in (("T1", MODEL + "-b2"), ("T2", "router/" + MODEL)):
        log.append("item.completed", rid, {"kind": "task", "author_model": longer, "note": NAME})
        data = _events(proj, "item.completed")[-1].data
        assert data["author_model"] == longer and NAME not in data["note"]
