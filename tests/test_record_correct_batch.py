"""`ddflow correct` on MANY records: one approval request for the whole list (bug Bd8af49e843).

Correcting one field on dozens of records used to file one request per record. A batch files
ONE request that lists every record with its old and its new value; a person approves it once
and it is spent per record. The state is read again per record at use: a record that changed
since the request is skipped and named, never silently corrected.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import state as _state

from ddflow.core.handlers.asks import asks_of
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.surfaces.mcp import Server

WRONG = "wrong-model"
RIGHT = "right-model"
IDS = ("T1", "T2", "T3")
WHY = "recorded as the wrong model"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    carol = EventLog(repo, "carol")
    for rid in IDS:
        carol.append("task.added", rid, {"title": f"task {rid}", "body": "b"})
        carol.append(
            "item.completed", rid, {"kind": "task", "author_model": WRONG, "model_source": "flag"}
        )
    return repo


def _batch(*ids, text=RIGHT):
    argv = ["correct", "--field", "author_model", "--text", text, "--reason", WHY]
    for rid in ids:
        argv += ["--ids", rid]
    return argv


def _asks(repo):
    return asks_of(_state(repo))


def _corrections(repo):
    return [e for e in EventLog(repo).read_all() if e.kind == "record.corrected"]


def _models(repo):
    return {rid: _state(repo).items[rid].author_model for rid in IDS}


def _request(repo, argv, agent="bob"):
    code, out, err = run_cli(repo, *argv, "--approval", "request", agent=agent)
    assert code == 3, (out, err)
    return re.search(r"approval (Q[0-9a-f]+)", err).group(1)


def _approve(repo, ask_id):
    digest = _asks(repo)[ask_id]["digest"]
    code, out, err = run_cli(repo, "approvals", "approve", ask_id, "--digest", digest[:12])
    assert code == 0, (out, err)


def _call(repo, agent, **args):
    # The connection's own identity, not `as_agent`: a declared identity would follow this
    # process into the subprocess that plays the PERSON approving.
    reply = Server(repo, agent=agent).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_task", "arguments": {"action": "correct", **args}},
        }
    )
    text = reply["result"]["content"][0]["text"]
    try:
        return json.loads(text)
    except ValueError:
        return text


def test_a_batch_of_three_files_one_request_and_one_approval_corrects_all(proj):
    """The regression test of Bd8af49e843."""
    argv = _batch(*IDS)
    code, _o, err = run_cli(proj, *argv, agent="bob")
    assert code == 3 and "--approval request" in err, err
    assert not _asks(proj) and not _corrections(proj), "a refusal writes nothing"

    ask_id = _request(proj, argv)
    asks = _asks(proj)
    assert list(asks) == [ask_id], "ONE request for the three records"
    row = asks[ask_id]
    assert row["verb"] == "record.correct" and row["uses"] == 3
    # The question shows every id with its old and its new value.
    assert f'was "{WRONG}" [3]: task T1, task T2, task T3' in row["text"], row["text"]
    assert f'"{RIGHT}"' in row["text"] and "3 record(s)" in row["text"]
    assert not _corrections(proj), "a request corrects nothing"

    _approve(proj, ask_id)
    code, out, err = run_cli(proj, "--json", *argv, "--approval", ask_id, agent="bob")
    assert code == 0, (out, err)
    assert sorted(json.loads(out)["corrected"]) == list(IDS)
    assert _models(proj) == dict.fromkeys(IDS, RIGHT)
    done = _corrections(proj)
    assert [e.subject for e in done] == list(IDS)
    assert all(e.data["approval"]["ask"] == ask_id for e in done)
    row = _asks(proj)[ask_id]
    assert row["used"] == row["uses"] == 3, "spent per record, and spent"
    assert [c["effect"] for c in row["consumed"]] == list(IDS)

    # Spent is spent: the same approval corrects nothing a second time.
    EventLog(proj, "carol").append(
        "item.completed", "T1", {"kind": "task", "author_model": WRONG, "model_source": "flag"}
    )
    code, _o, err = run_cli(proj, *argv, "--approval", ask_id, agent="bob")
    assert code == 3, err
    assert _state(proj).items["T1"].author_model == WRONG


def test_a_record_changed_since_the_request_is_skipped_and_named(proj):
    argv = _batch(*IDS)
    ask_id = _request(proj, argv)
    _approve(proj, ask_id)
    # T2 changes between the request and its use: the person approved "wrong-model -> right".
    EventLog(proj, "carol").append(
        "item.completed", "T2", {"kind": "task", "author_model": "third-model", "model_source": "x"}
    )
    code, out, err = run_cli(proj, "--json", *argv, "--approval", ask_id, agent="bob")
    assert code == 0, (out, err)
    data = json.loads(out)
    assert sorted(data["corrected"]) == ["T1", "T3"]
    assert [s["id"] for s in data["skipped"]] == ["T2"]
    assert "changed" in data["skipped"][0]["why"]
    assert _models(proj) == {"T1": RIGHT, "T2": "third-model", "T3": RIGHT}
    assert [e.subject for e in _corrections(proj)] == ["T1", "T3"]
    assert _asks(proj)[ask_id]["used"] == 2, "no use is spent on a record that was not corrected"

    # The text form names it too.
    EventLog(proj, "carol").append(
        "item.completed", "T1", {"kind": "task", "author_model": "again", "model_source": "x"}
    )
    code, out, err = run_cli(proj, *argv, "--approval", ask_id, agent="bob")
    assert "T1" in out + err and "skipped" in out + err, (out, err)
    assert _state(proj).items["T1"].author_model == "again"


def test_an_agent_cannot_approve_its_own_batch_request(proj):
    argv = _batch(*IDS)
    ask_id = _request(proj, argv)
    digest = _asks(proj)[ask_id]["digest"]
    code, _o, _e = run_cli(
        proj, "approvals", "approve", ask_id, "--digest", digest[:12], agent="bob"
    )
    assert code != 0
    assert _asks(proj)[ask_id]["state"] == "pending"
    code, _o, err = run_cli(proj, *argv, "--approval", ask_id, agent="bob")
    assert code == 3 and "not answered" in err, err
    assert not _corrections(proj)


def test_the_approval_is_of_this_list_and_this_value_only(proj):
    ask_id = _request(proj, _batch("T1", "T2"))
    _approve(proj, ask_id)
    for argv in (_batch(*IDS), _batch("T1", "T2", text="another-model")):
        code, _o, err = run_cli(proj, *argv, "--approval", ask_id, agent="bob")
        assert code == 3, err
    assert not _corrections(proj)
    # A part of the approved list is within it: one record now, the other later.
    code, out, err = run_cli(proj, *_batch("T2"), "--approval", ask_id, agent="bob")
    assert code == 0, (out, err)
    assert _models(proj) == {"T1": WRONG, "T2": RIGHT, "T3": WRONG}
    assert _asks(proj)[ask_id]["used"] == 1


def test_a_batch_works_end_to_end_over_mcp(proj):
    """No terminal for the agent: the records go as `edits`, a property the family already
    lists, on the existing `correct` action."""
    edits = json.dumps([{"id": rid} for rid in IDS])
    args = {"edits": edits, "field": "author_model", "text": RIGHT, "reason": WHY}
    out = _call(proj, "bob", **args, approval="request")
    text = json.dumps(out)
    ask_id = re.search(r"(Q[0-9a-f]{6,})", text).group(1)
    assert list(_asks(proj)) == [ask_id]
    # The reply carries the whole list, old and new value of each: no terminal is needed to
    # read what a long question only counts. Asking again returns the same request.
    listed = out["records"]
    assert out["refusal"]["exit"] == 3 and out["approval"] == ask_id
    assert [(r["id"], r["old"], r["new"]) for r in listed] == [(i, WRONG, RIGHT) for i in IDS]
    again = _call(proj, "bob", **args, approval="request")
    assert ask_id in json.dumps(again) and list(_asks(proj)) == [ask_id]
    _approve(proj, ask_id)
    out = _call(proj, "bob", **args, approval=ask_id)
    assert isinstance(out, dict) and sorted(out.get("corrected", [])) == list(IDS), out
    assert _models(proj) == dict.fromkeys(IDS, RIGHT)
    # A client that validates against the advertised schema can make both calls: every
    # argument of the single and the batch form is a listed property of the family.
    from ddflow.surfaces.tools.family_schema import family_entry

    task = family_entry("ddflow_task")
    props = task["inputSchema"]["properties"]
    assert {"id", "edits", "field", "text", "reason", "approval"} <= set(props), sorted(props)
    assert "correct(field,text,reason)" in task["description"]
    # No new always-listed tool: the batch is the existing action of the existing family.
    from ddflow.surfaces.tools import TOOLS

    assert not [t for t in TOOLS if "batch" in t and "correct" in t]


def test_a_batch_file_carries_the_evidence_and_the_request_can_be_listed(proj, tmp_path):
    spec = tmp_path / "batch.json"
    spec.write_text(
        json.dumps(
            {
                "field": "author_model",
                "text": RIGHT,
                "reason": WHY,
                "records": [{"id": "T1", "evidence": "commit abc by the kimi lane"}, "T2", "T3"],
            }
        )
    )
    argv = ["correct", "--batch", str(spec)]
    ask_id = _request(proj, argv)
    text = _asks(proj)[ask_id]["text"]
    assert "3 record(s)" in text and "commit abc by the kimi lane" in text
    # Same old value, other evidence: two lines, and every record is on one of them.
    assert f'was "{WRONG}" [1]: task T1' in text and f'was "{WRONG}" [2]: task T2, task T3' in text
    assert f"ddflow correct --approval {ask_id}" in text

    # The pointer lists the whole batch, old and new value of each, and writes nothing.
    code, out, err = run_cli(proj, "correct", "--approval", ask_id, agent="bob")
    assert code == 0, (out, err)
    for rid in IDS:
        assert rid in out
    assert WRONG in out and RIGHT in out and not _corrections(proj)

    _approve(proj, ask_id)
    code, out, err = run_cli(proj, *argv, "--approval", ask_id, agent="bob")
    assert code == 0, (out, err)
    assert _models(proj) == dict.fromkeys(IDS, RIGHT)


def test_a_person_corrects_a_batch_directly_and_a_bad_batch_is_refused_whole(proj):
    code, _o, err = run_cli(proj, *_batch("T1", "NOPE"))
    assert code == 1 and "NOPE" in err, err
    code, _o, err = run_cli(proj, *_batch("T1", "T1"))
    assert code == 1 and "twice" in err, err
    code, _o, err = run_cli(proj, *_batch("T1"), "--secret")
    assert code == 1 and "secret" in err, err
    assert not _corrections(proj), "a refused batch corrects none of its records"
    code, out, err = run_cli(proj, *_batch(*IDS))
    assert code == 0, (out, err)
    assert _models(proj) == dict.fromkeys(IDS, RIGHT) and not _asks(proj)


def test_a_batch_is_bounded(proj):
    (proj / ".ddflow" / "config.toml").write_text(
        (proj / ".ddflow" / "config.toml").read_text() + "\n[records]\ncorrect_batch_max = 2\n"
    )
    code, _o, err = run_cli(proj, *_batch(*IDS))
    assert code == 1 and "correct_batch_max" in err, err
    assert not _corrections(proj)


def test_a_record_that_already_holds_the_value_is_not_asked_for_and_not_in_the_way(proj):
    EventLog(proj, "carol").append(
        "item.completed", "T3", {"kind": "task", "author_model": RIGHT, "model_source": "flag"}
    )
    argv = _batch(*IDS)
    ask_id = _request(proj, argv)
    row = _asks(proj)[ask_id]
    assert row["uses"] == 2 and "task T3" not in row["text"], row["text"]
    _approve(proj, ask_id)
    # The SAME command is re-run: T3, which the request never listed, is named, not refused.
    code, out, err = run_cli(proj, "--json", *argv, "--approval", ask_id, agent="bob")
    assert code == 0, (out, err)
    data = json.loads(out)
    assert sorted(data["corrected"]) == ["T1", "T2"]
    assert [s["id"] for s in data["skipped"]] == ["T3"] and data["uses_left"] == 0


def test_an_agent_corrects_a_batch_of_its_own_records_without_asking(proj):
    assert run_cli(proj, *_batch(*IDS), agent="carol")[0] == 0
    assert _models(proj) == dict.fromkeys(IDS, RIGHT) and not _asks(proj)


def test_the_question_lists_every_record_of_the_largest_batch(repo):
    """What a person approves is what they read: no knob and no length hides a record. The
    question is rendered for a batch as large as the bound, with several old values."""
    from ddflow.config import Config
    from ddflow.services import correct_batch as CB

    run_cli(repo, "init")
    n = Config().records.correct_batch_max * 3  # a project that raised the bound, too
    log = EventLog(repo, "bob")
    rows = tuple(
        CB.Row("task", f"T{i:04d}", "author_model", f"old-{i % 3}", "src" if i % 2 else "")
        for i in range(n)
    )
    batch = CB.Batch("author_model", RIGHT, rows, 300)
    filed = CB.file(log, Config.load(repo), _state(repo), "bob", batch, WHY)
    row = _asks(repo)[filed.id]
    assert row["uses"] == n
    listed = re.findall(r"task (T\d{4})", row["text"])
    assert sorted(listed) == [r.id for r in rows], "every id, each exactly once"
    assert "more record" not in row["text"] and "not shown" not in row["text"]
    counts = [int(c) for c in re.findall(r"was \"old-\d\" \[(\d+)\]", row["text"])]
    assert sum(counts) == n and len(counts) == 6  # 3 old values x with/without evidence
    assert CB.stored(row) == batch, "what the request keeps is the batch, whole"


def test_already_holding_is_judged_on_the_whole_value_not_on_a_shown_head(proj):
    from ddflow.services import correct_batch as CB

    long_new = "n" * 5000
    assert CB.whole(long_new) == long_new, "shown never clips: it is what values are compared by"
    EventLog(proj, "carol").append("task.updated", "T1", {"body": "n" * 4999 + "x"})
    argv = ["correct", "--ids", "T1", "--field", "body", "--text", long_new, "--reason", WHY]
    ask_id = _request(proj, argv)
    _approve(proj, ask_id)
    code, out, err = run_cli(proj, "--json", *argv, "--approval", ask_id, agent="bob")
    assert code == 0 and json.loads(out)["corrected"] == ["T1"], (out, err)
    assert _state(proj).items["T1"].body == long_new


def test_one_string_of_ids_is_a_list_and_a_bad_one_is_a_refusal_not_a_traceback(proj):
    entry = json.dumps({"id": "T1", "evidence": "commit abc, then the transcript"})
    base = ["--field", "author_model", "--text", RIGHT, "--reason", WHY]
    ask_id = _request(proj, ["correct", "--ids", entry, "--ids", "T2", *base])
    text = _asks(proj)[ask_id]["text"]
    assert "commit abc, then the transcript" in text and "task T2" in text
    for bad in ("[not json", '{"id": '):
        out = _call(proj, "bob", edits=bad, field="author_model", text=RIGHT, reason=WHY)
        assert "not an id or a JSON object" in json.dumps(out), out
    out = _call(proj, "bob", edits="T1,T2", field="author_model", text=RIGHT, reason=WHY)
    assert "--approval request" in json.dumps(out), out
    from ddflow.surfaces.declared import record_correct as S

    one = {"id": "T1", "evidence": "chat"}
    assert S._batch_of({"edits": one}, "")[0]["ids"] == ["T1"], "one object is one entry"
    for scalar in (42, True):
        got, why = S._batch_of({"edits": scalar}, "")
        assert got is None and "not an id or a JSON object" in why
    for not_a_path in (42, {"field": "author_model", "records": ["T1"]}):
        got, why = S._batch_of({"batch": not_a_path}, "")
        assert got is None and "`edits`" in why


def test_nothing_in_the_request_can_add_a_line_to_the_question(proj):
    forged = 'author_model\n  new     : "smuggled"'
    argv = ["correct", "--ids", "T1", "--field", forged, "--text", RIGHT, "--reason", WHY]
    code, _o, err = run_cli(proj, *argv, "--approval", "request", agent="bob")
    assert code == 1 and "no field" in err and not _asks(proj), err
    entry = json.dumps({"id": "T1", "evidence": 'x\n  new     : "smuggled"'})
    ask_id = _request(proj, [*_batch(), "--ids", entry])
    lines = _asks(proj)[ask_id]["text"].splitlines()
    assert sum(ln.lstrip().startswith("new ") for ln in lines) == 1, lines


def test_asking_for_a_request_nobody_needs_corrects_as_the_single_form_does(proj):
    """Parity with `ddflow correct ID`: an agent's own records need nobody, `request` or not."""
    code, out, err = run_cli(proj, *_batch("T1", "T2"), "--approval", "request", agent="carol")
    assert code == 0 and not _asks(proj), (out, err)
    one = ("correct", "T3", "--field", "author_model", "--text", RIGHT, "--reason", WHY)
    code, out, err = run_cli(proj, *one, "--approval", "request", agent="carol")
    assert code == 0 and not _asks(proj), (out, err)
    assert _models(proj) == dict.fromkeys(IDS, RIGHT)


def test_the_bound_is_checked_before_any_work_on_the_list(proj):
    from ddflow.api import record_correct_batch as RB
    from ddflow.config import Config

    class Counted(list):
        scans = 0

        def count(self, x):  # the quadratic duplicate scan this guards against
            Counted.scans += 1
            return super().count(x)

    ids = Counted(f"X{i}" for i in range(5000))
    out = RB._check_list(Config().records, ids, False)
    assert out is not None and "correct_batch_max" in out.reason and Counted.scans == 0


def test_a_long_old_value_is_kept_as_head_and_digest_and_still_compared_exactly(proj):
    """A batch of long texts must not become a request of that size, nor compare loosely."""
    long_a, long_b = "a" * 5000, "a" * 4999 + "b"
    carol = EventLog(proj, "carol")
    for rid in ("T1", "T2"):
        carol.append("task.updated", rid, {"body": long_a})
    argv = ["correct", "--ids", "T1", "--ids", "T2", "--field", "body", "--text", "short"]
    argv += ["--reason", WHY]
    ask_id = _request(proj, argv)
    row = _asks(proj)[ask_id]
    assert len(row["canon"]) < 3000 and "digest" in row["canon"], len(row["canon"])
    _approve(proj, ask_id)
    carol.append("task.updated", "T2", {"body": long_b})  # same head, same length, other text
    code, out, err = run_cli(proj, "--json", *argv, "--approval", ask_id, agent="bob")
    assert code == 0, (out, err)
    data = json.loads(out)
    assert data["corrected"] == ["T1"] and [s["id"] for s in data["skipped"]] == ["T2"], data
    assert _state(proj).items["T2"].body == long_b


def test_a_record_removed_since_the_request_is_skipped_and_the_rest_corrected(proj):
    argv = _batch(*IDS)
    ask_id = _request(proj, argv)
    _approve(proj, ask_id)
    EventLog(proj, "carol").append("task.removed", "T2", {})
    assert "T2" not in _state(proj).items or _state(proj).items["T2"].removed
    code, out, err = run_cli(proj, "--json", *argv, "--approval", ask_id, agent="bob")
    assert code == 0, (out, err)
    data = json.loads(out)
    assert sorted(data["corrected"]) == ["T1", "T3"]
    assert [s["id"] for s in data["skipped"]] == ["T2"] and "any more" in data["skipped"][0]["why"]


def test_a_batch_may_clear_a_field_and_a_missing_text_is_still_refused(proj, tmp_path):
    argv = ["correct", "--ids", "T1", "--ids", "T2", "--field", "body", "--reason", WHY]
    code, _o, err = run_cli(proj, *argv)
    assert code == 1 and "give the new text" in err, err
    code, out, err = run_cli(proj, *argv, "--text", "")
    assert code == 0, (out, err)
    assert _state(proj).items["T1"].body == "" and _state(proj).items["T2"].body == ""
    spec = tmp_path / "b.json"
    spec.write_text(json.dumps({"field": "body", "text": "", "reason": WHY, "records": ["T3"]}))
    assert run_cli(proj, "correct", "--batch", str(spec))[0] == 0
    assert _state(proj).items["T3"].body == ""


def test_the_reason_is_part_of_what_was_approved(proj):
    ask_id = _request(proj, _batch(*IDS))
    _approve(proj, ask_id)
    argv = [a if a != WHY else "a typo" for a in _batch(*IDS)]
    code, _o, err = run_cli(proj, *argv, "--approval", ask_id, agent="bob")
    assert code == 3 and not _corrections(proj), err
    assert _asks(proj)[ask_id]["used"] == 0


def test_text_the_log_rewrites_in_the_question_does_not_strand_the_approval(proj):
    """The log redacts a home path in an ask's TEXT; the canonical record a batch is read
    back from is kept verbatim, so the approved request is still the request."""
    home = str(Path.home() / "src" / "x")
    entry = json.dumps({"id": "T1", "evidence": f"transcript under {home}"})
    argv = [*_batch("T2"), "--ids", entry]
    ask_id = _request(proj, argv)
    from ddflow.services import correct_batch as CB

    kept = CB.stored(_asks(proj)[ask_id])
    assert kept is not None and home in kept.by_id()["T1"].evidence
    _approve(proj, ask_id)
    code, out, err = run_cli(proj, "--json", *argv, "--approval", ask_id, agent="bob")
    assert code == 0 and sorted(json.loads(out)["corrected"]) == ["T1", "T2"], (out, err)


def test_a_record_id_cannot_add_a_line_and_a_malformed_request_is_no_batch(proj):
    from ddflow.services import correct_batch as CB

    odd = 'T9\n  new     : "smuggled"'
    carol = EventLog(proj, "carol")
    carol.append("task.added", odd, {"title": "t", "body": "b"})
    carol.append("item.completed", odd, {"kind": "task", "author_model": WRONG})
    ask_id = _request(proj, _batch(odd, "T1"))
    row = _asks(proj)[ask_id]
    lines = row["text"].splitlines()
    assert sum(ln.lstrip().startswith("new ") for ln in lines) == 1, lines
    # A stored record of another shape (a later version, a damaged one) is not read as a batch.
    canon = json.loads(row["canon"])
    state = json.loads(canon["state"])
    for bad in ({**state, "v": "correct.batch@9"}, {**state, "rows": [["task", "T1"]]}):
        assert CB.stored({**row, "canon": json.dumps({**canon, "state": json.dumps(bad)})}) is None
