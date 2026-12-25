"""`<private>...</private>` spans never reach a record (CM-private-span, D-agent-memory-defaults 8).

`strip_private` is the one function; the write paths (session prompt and note, memory, lesson,
and the event log under them) use it and say how many spans they stripped."""

from __future__ import annotations

import subprocess

import pytest

from ddflow import api as A
from ddflow.core.redact import private_note, strip_private
from ddflow.infra.log import EventLog

SECRET = "hunter-two-moon"


@pytest.mark.parametrize(
    ("text", "clean", "n"),
    [
        ("plain words", "plain words", 0),
        (f"a <private>{SECRET}</private> b", "a  b", 1),
        (f"<PRIVATE>{SECRET}</Private>x<private>y</private>", "x", 2),
        (f"a < private >{SECRET}< / private > b", "a  b", 1),
        # unclosed: strips to the end of the text
        (f"keep <private>{SECRET} and the rest", "keep ", 1),
        # nested: the span ends at the matching outer close
        (f"a<private>x<private>{SECRET}</private>y</private>z", "az", 1),
        # nested and unclosed: to the end
        (f"a<private>x<private>{SECRET}</private>y", "a", 1),
        # a stray close means the opening was lost: all before it goes (fail closed)
        (f"{SECRET} oops</private> tail", " tail", 1),
        # a mark cut off before its `>`: an opener hides the rest, a stray closer what came before
        (f"keep <private {SECRET}", "keep ", 1),
        (f"{SECRET} </private tail", "", 1),
    ],
)
def test_strip_private_cases(text, clean, n):
    out, spans = strip_private(text)
    assert (out, spans) == (clean, n)
    assert SECRET not in out


def test_private_note_text():
    assert private_note(0) == ""
    assert private_note(1) == "1 private span(s) stripped"


def _stored(repo) -> str:
    return "\n".join(e.raw if hasattr(e, "raw") else str(e.data) for e in EventLog(repo).read_all())


def test_prompt_and_note_store_no_span(repo):
    p = A.session_prompt(repo, "", f"do it <private>{SECRET}</private> now", agent="a")
    n = A.session_note(repo, "", f"note <private>{SECRET}</private>", agent="a")
    assert p.exit == 0 and p.data["private_spans"] == 1
    assert n.exit == 0 and n.data["private_spans"] == 1
    assert SECRET not in _stored(repo)


def test_memory_and_lesson_store_no_span(repo):
    m = A.memory_add(repo, f"fact <private>{SECRET}</private> here", agent="a")
    lsn = A.lesson_add(
        repo,
        A.LessonDraft(title="t", rule=f"r <private>{SECRET}</private>", why="w"),
        agent="a",
    )
    assert m.data["private_spans"] == 1 and lsn.data["private_spans"] == 1
    assert SECRET not in _stored(repo)


def test_log_layer_strips_what_an_api_forgot(repo):
    EventLog(repo).append("session.note", "s1", {"text": f"x <private>{SECRET}</private>"})
    assert SECRET not in _stored(repo)


def test_no_tag_leaves_output_unchanged(repo):
    out = A.session_prompt(repo, "", "plain prompt", agent="a")
    assert "private_spans" not in out.data


def test_def_fields_strip_private(repo):
    EventLog(repo).append(
        "def.recorded",
        "d1",
        {
            "kind": "story",
            "fields": {"body": f"k <private>{SECRET}</private>", "n": ["<private>x"]},
        },
    )
    stored = _stored(repo)
    assert SECRET not in stored and "<private>" not in stored


def test_private_only_words_record_nothing(repo):
    p = A.session_prompt(repo, "", f"<private>{SECRET}</private>", agent="a")
    n = A.session_note(repo, "", f"<private>{SECRET}</private>", agent="a")
    assert p.exit != 0 and n.exit != 0
    assert not [e for e in EventLog(repo).read_all() if e.kind.startswith("session.")]


def test_private_only_capture_is_empty(repo):
    from ddflow.config import Config
    from ddflow.services import sessions as S

    log = EventLog(repo)
    assert S.capture_prompt(log, Config(), "h1", f"<private>{SECRET}</private>") == "empty"
    assert not log.read_all()


def test_lesson_pattern_is_stripped_before_the_scan(repo):
    (repo / "a.txt").write_text("foo\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    out = A.lesson_add(
        repo,
        A.LessonDraft(
            title="t", rule="r", pattern=f"<private>{SECRET}</private>foo", globs="*.txt"
        ),
        agent="a",
    )
    assert out.data["private_spans"] == 1
    assert out.data["sites"] == 1  # scanned as `foo`, the pattern that is stored
    assert SECRET not in _stored(repo)


def test_lookup_fields_strip_private_too(repo):
    m = A.memory_add(repo, "fact", tags=f"<private>{SECRET}</private>,keep", agent="a")
    assert m.data["private_spans"] == 1
    assert [e.data["tags"] for e in EventLog(repo).read_all() if e.kind == "memory.recorded"] == [
        ["keep"]
    ]
    A.lesson_add(
        repo, A.LessonDraft(title="t", rule="r", globs=f"<private>{SECRET}</private>"), agent="a"
    )
    stored = _stored(repo)
    assert SECRET not in stored
    assert "keep" in stored


def test_mcp_and_cli_json_carry_the_count(repo):
    import json

    from conftest import run_cli

    run_cli(repo, "init")
    tag = f"<private>{SECRET}</private>"
    for argv in (
        ("session", "prompt", "--text", f"go {tag}"),
        ("session", "note", "--text", f"go {tag}"),
        ("memory", "add", f"fact {tag}"),
        ("lesson", "add", "--title", "t", "--rule", f"r {tag}"),
    ):
        code, out, err = run_cli(repo, "--json", *argv)
        assert code == 0, err
        assert json.loads(out)["private_spans"] == 1, argv
    # the MCP projections list `private_spans` too: tests/golden/json/result_schemas.json


def test_lesson_globs_are_stripped_before_the_scan(repo):
    (repo / "a.txt").write_text("foo\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    out = A.lesson_add(
        repo,
        A.LessonDraft(
            title="t", rule="r", pattern="foo", globs=f"<private>{SECRET}</private>*.txt"
        ),
        agent="a",
    )
    assert out.data["sites"] == 1


def test_private_only_lesson_title_records_nothing(repo):
    out = A.lesson_add(
        repo, A.LessonDraft(title=f"<private>{SECRET}</private>", rule="r"), agent="a"
    )
    assert out.exit != 0
    assert not [e for e in EventLog(repo).read_all() if e.kind == "lesson.recorded"]


def test_decision_strips_and_refuses_private_only(repo):
    from ddflow.api.decisions import Draft

    bad = A.decision_add(repo, Draft(title="t", decision=f"<private>{SECRET}</private>"), agent="a")
    assert bad.exit != 0
    ok = A.decision_add(
        repo, Draft(title="t", decision=f"use x <private>{SECRET}</private>"), agent="a"
    )
    assert ok.exit == 0
    assert SECRET not in _stored(repo)
    assert len([e for e in EventLog(repo).read_all() if e.kind == "decision.recorded"]) == 1


def test_a_longer_word_is_no_mark():
    text = "a <privately>x</privately> <private-notes>y"
    assert strip_private(text) == (text, 0)


@pytest.mark.parametrize(
    "text",
    [
        "crash in <private/qobject_p.h> when the list is empty",
        "paste the <private key> here, then restart",
        "< private notes > are kept too",
        "List<Private, Public> and a </private/x.h> path",
    ],
)
def test_a_tag_that_says_more_than_private_is_text(text):
    """B585da0f38d: a header or a placeholder counted as an unclosed mark and deleted the rest."""
    assert strip_private(text) == (text, 0)


@pytest.mark.parametrize(
    ("text", "clean", "n"),
    [
        # no `>` before the next `<` or the end of the line: a mark cut off, which still hides
        (f"keep <private {SECRET}\nnext line -> more", "keep ", 1),
        (f"keep <private\n{SECRET}\n-> more", "keep ", 1),
        (f"keep <private {SECRET}</private> tail", "keep  tail", 1),
        (f"{SECRET} </private tail\n-> more", "", 1),
        # a mark with words in it opens nothing, so its close is a stray one: fail closed
        (f"keep <private why>{SECRET}</private> tail", " tail", 1),
    ],
)
def test_a_mark_cut_off_before_its_end_still_hides(text, clean, n):
    assert strip_private(text) == (clean, n)


@pytest.mark.parametrize(
    "argv",
    [
        ("bug", "found", "--summary"),
        ("task", "add", "T9", "--title"),
        ("phase", "add", "P9", "--title"),
        ("decision", "add", "--title", "t", "--decision"),
        ("research", "add", "--question"),
    ],
    ids=lambda a: " ".join(a[:2]),
)
def test_every_write_says_that_a_span_was_left_out(repo, argv):
    from conftest import run_cli

    run_cli(repo, "init")
    tail = ("--verdict", "THEORETICAL") if argv[0] == "research" else ()
    code, out, err = run_cli(repo, *argv, f"it fails <private>{SECRET}</private> here", *tail)
    assert code == 0, out + err
    assert (out + err).count("private span(s) stripped") == 1, out + err
    assert SECRET not in _stored(repo)
    code, out, err = run_cli(repo, "status")
    assert "stripped" not in out + err


def test_a_command_that_counts_its_spans_says_it_once(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    code, out, err = run_cli(repo, "memory", "add", f"fact <private>{SECRET}</private> here")
    assert code == 0 and (out + err).count("private span(s) stripped") == 1, out + err


def test_over_mcp_a_write_says_it_and_the_next_call_does_not(repo):
    from conftest import run_cli

    from ddflow.surfaces.mcp import Server
    from ddflow.surfaces.tools import TOOLS

    run_cli(repo, "init")
    server = Server(repo)

    def call(tool, **args):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
        got = server.handle({**msg, "params": {"name": tool, "arguments": args}})["result"]
        assert not got.get("isError"), got
        return "\n".join(c["text"] for c in got["content"])

    span = f"it fails <private>{SECRET}</private> here"
    said = call("ddflow_bug_found", summary=span)
    assert "private span(s) stripped" in said and SECRET not in said
    # a tool that counts its spans is not doubled
    said = call("ddflow_memory_add", text=span)
    assert '"private_spans":1' in said and "stripped" not in said
    # a tool that answers in prose says it too
    prose = [n for n, s in TOOLS.items() if s.get("text")]
    assert "ddflow_review_triage" in prose
    run_cli(repo, "task", "add", "T1", "--title", "t")
    finding = {"digest": "d1", "severity": "LOW", "title": "x", "location": "a.py:1", "detail": "x"}
    evidence = {"reviewer": "r", "model": "m", "findings": 1, "chunk_findings": [finding]}
    EventLog(repo).append("gate.failed", "T1", {"gate": "critic", "evidence": evidence})
    said = call(
        "ddflow_review_triage", id="T1", gate="critic", finding=1, verdict="confirmed",
        probe=f"a.py:1 {span}",
    )  # fmt: skip
    assert "private span(s) stripped" in said and SECRET not in said
    assert "stripped" not in call("ddflow_status")


def test_the_mcp_notice_keeps_an_error_reply_and_reads_no_words_as_a_count():
    from ddflow.surfaces.mcp import _reply as H

    error = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "x"}}
    assert H._say_left_out(dict(error)) == error

    def said(*texts: str) -> bool:
        content = [{"type": "text", "text": t} for t in texts]
        reply = H._say_left_out({"result": {"content": content}})
        return any("stripped" in c["text"] for c in reply["result"]["content"])

    assert said('say "private_spans": 1') and said('{"title":"\\"private_spans\\":1"}')
    assert not said('{"id":"m","private_spans":1}')
    assert said() and not said("details", '{"private_spans":1}')


@pytest.mark.parametrize("stdout", ["claimed T1", ""])
def test_a_write_in_a_fresh_process_passes_the_notice_on(repo, monkeypatch, stdout):
    from types import SimpleNamespace

    from ddflow.core.redact import PRIVATE_LEFT_OUT
    from ddflow.surfaces import mcp_codeskew as CS

    monkeypatch.setattr(CS, "changed", lambda: ["ddflow/x.py"])
    monkeypatch.setattr(CS, "fresh_cli", lambda *a: (0, stdout, f"ddflow: {PRIVATE_LEFT_OUT}\n"))
    out = CS.fresh_write(SimpleNamespace(repo=repo), "ddflow_claim", {"id": "T1"}, "bot")
    assert "\n".join(c["text"] for c in out["content"]).count(PRIVATE_LEFT_OUT) == 1


def test_a_private_span_in_the_session_id_is_not_stored(repo):
    out = A.session_note(repo, f"s-<private>{SECRET}</private>", "plain note", agent="a")
    assert out.exit == 0
    raw = "".join(p.read_text() for p in (repo / ".ddflow").rglob("*.jsonl"))
    assert SECRET not in raw


def test_explicit_ids_and_decline_never_store_a_span(repo):
    from ddflow.api.decisions import Draft

    tag = f"<private>{SECRET}</private>"
    A.memory_add(repo, "fact", id=f"m-{tag}", agent="a")
    A.lesson_add(repo, A.LessonDraft(title="t", rule="r", id=f"l-{tag}"), agent="a")
    A.decision_add(repo, Draft(title="t", decision="d", id=f"d-{tag}"), agent="a")
    EventLog(repo).append("session.note", f"s-{tag}", {"text": "x"})  # the log's own backstop
    bad = A.session_decline(repo, "", tag, agent="a")
    assert bad.exit != 0
    ok = A.session_decline(repo, "", f"done {tag}", agent="a")
    assert ok.exit == 0 and ok.data["private_spans"] == 1
    raw = "".join(p.read_text() for p in (repo / ".ddflow").rglob("*.jsonl"))
    assert SECRET not in raw


def test_lesson_cli_reports_no_scan_for_a_private_only_pattern(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    code, out, _e = run_cli(
        repo,
        "lesson",
        "add",
        "--title",
        "t",
        "--rule",
        "r",
        "--pattern",
        f"<private>{SECRET}</private>",
    )
    assert code == 0 and "inventory" not in out


def test_private_spans_in_mapping_keys_are_not_stored(repo):
    """Bug Bcdac6b1513: `_map_leaves` kept every mapping key, so a span in a key of a nested
    payload or of `def.fields` reached the shard. The key is stripped; one that empties or
    collides with another stays distinct (no value is lost) and no span survives."""
    tag = f"<private>{SECRET}</private>"
    log = EventLog(repo)
    log.append(
        "def.recorded", "d2", {"kind": "story", "fields": {f"k{tag}": "v", tag: "w", "k": "x"}}
    )
    log.append("session.note", "s2", {"text": "t", "extra": {f"a{tag}": {f"b{tag}": 1}}})
    raw = "".join(p.read_text() for p in (repo / ".ddflow").rglob("*.jsonl"))
    assert SECRET not in raw and "<private>" not in raw
    fields = [e.data["fields"] for e in log.read_all() if e.kind == "def.recorded"][-1]
    assert set(fields.values()) == {"v", "w", "x"}, fields  # nothing was overwritten
    assert "k" in fields
