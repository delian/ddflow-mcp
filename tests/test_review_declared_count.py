"""A reply that declares findings ddflow cannot read is no clean review
(B-review-declared-findings-unparsed).

The prompt showed the severity and the place in angle brackets and models copied them: 2,431 stored
replies said "STATUS: FINDINGS n", none was read, and the piece counted as reviewed and clean. The
first lines below are from stored replies of each reviewer."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from review_delta_support import _ev, _review, _setup
from test_review_chunks import _command_reviewer, _three_files

from ddflow.services.review import PARTIAL, REVIEWED, parse, review

TEXT = "A paragraph that says what is wrong."


def _reply(*heads: str, declared: int | None = None) -> str:
    body = "".join(f"{head}\n{TEXT}\n\n" for head in heads)
    return (
        f"I read it all.\n\n{body}STATUS: FINDINGS {len(heads) if declared is None else declared}\n"
    )


@pytest.mark.parametrize(
    ("head", "severity", "place"),
    [
        # gemini-3.5-flash-lite, 2,213 replies
        ("FINDING <severity: HIGH> <ddflow/services/ci/ruff.py:72>", "HIGH", "ddflow/services/ci/ruff.py:72"),
        ("FINDING <severity: MEDIUM> ddflow/adapters/fakes/fs.py:192", "MEDIUM", "ddflow/adapters/fakes/fs.py:192"),
        ("FINDING <HIGH> <ddflow/services/schedule_tick.py:465>", "HIGH", "ddflow/services/schedule_tick.py:465"),
        ("FINDING <severity: MEDIUM> [ddflow/services/adopt/_skills.py:16]", "MEDIUM", "ddflow/services/adopt/_skills.py:16"),
        ("FINDING <severity: MEDIUM|LOW> <ddflow/adapters/forge.py:1>", "MEDIUM", "ddflow/adapters/forge.py:1"),
        ("FINDING <severity: HIGH> [r-adapters] tests/test_x.py:5", "HIGH", "tests/test_x.py:5 [r-adapters]"),
        ("FINDING <severity: HIGH> <ddflow/a.py:38> [r-adapters]", "HIGH", "ddflow/a.py:38 [r-adapters]"),
        # lan-deepseek-v4-pro, 397
        ("FINDING 2 MEDIUM ddflow/api/review/scope.py:256-260", "MEDIUM", "ddflow/api/review/scope.py:256-260"),
        ("FINDING 1: HIGH ddflow/services/forbidden.py:_strip", "HIGH", "ddflow/services/forbidden.py:_strip"),
        # lan-deepseek-v4.1-flash, 60
        ("FINDING 1 (MEDIUM) ddflow/services/export/frame.py", "MEDIUM", "ddflow/services/export/frame.py"),
        ("FINDING [HIGH] tests/transcript.json:1444", "HIGH", "tests/transcript.json:1444"),
        ("### FINDING MEDIUM ddflow/infra/_local.py: `_present`", "MEDIUM", "ddflow/infra/_local.py: `_present`"),
        ("FINDING — MEDIUM — ddflow/core/schedule.py:286", "MEDIUM", "ddflow/core/schedule.py:286"),
        # kimi-k3, 36, and qwen3.8-flash-next-fp8
        ("**FINDING MEDIUM ddflow/api/testrun.py:63**", "MEDIUM", "ddflow/api/testrun.py:63"),
        ("    FINDING LOW tests/test_auto_heartbeat.py:102", "LOW", "tests/test_auto_heartbeat.py:102"),
        # lan-kimi-gates
        ("FINDING: LOW tests/test_harness_session.py:575", "LOW", "tests/test_harness_session.py:575"),
        ("FINDING 1 HIGH **ddflow/x.py:12**", "HIGH", "ddflow/x.py:12"),
        ("FINDING 1 HIGH __init__.py:42", "HIGH", "__init__.py:42"),
        ("**FINDING LOW ddflow/a.py:__init__**", "LOW", "ddflow/a.py:__init__"),
        # the exact form, of all
        ("FINDING HIGH ddflow/a.py:1", "HIGH", "ddflow/a.py:1"),
    ],
)  # fmt: skip
def test_a_finding_is_read_in_the_forms_the_reviewers_use(head, severity, place):
    findings, on_contract = parse(_reply(head))
    assert on_contract
    assert [(f.severity, f.location, f.detail) for f in findings] == [(severity, place, TEXT)]


def test_every_finding_of_a_mixed_reply_is_read():
    findings, on_contract = parse(_reply("FINDING HIGH a.py:1", "FINDING <severity: LOW> <b.py:2>"))
    assert on_contract and [f.location for f in findings] == ["a.py:1", "b.py:2"]


@pytest.mark.parametrize("quoted", [
    "    FINDING HIGH z.py:1",
    "+    FINDING <severity: HIGH> <z.py:1>",
    "The test expects `FINDING HIGH z.py:1` there.",
    '    "FINDING HIGH z.py:1\\n"',
])  # fmt: skip
@pytest.mark.parametrize("head", ["FINDING LOW a.py:1", "FINDING <severity: LOW> <a.py:1>"])
def test_a_line_quoted_from_the_diff_is_no_finding(head, quoted):
    text = f"{head}\nThe fake reviewer prints this:\n{quoted}\nand nobody reads it.\n\n"
    findings, on_contract = parse(f"{text}STATUS: FINDINGS 1\n")
    assert on_contract and [f.location for f in findings] == ["a.py:1"]
    assert quoted in findings[0].detail


@pytest.mark.parametrize("quoted", ["    FINDING HIGH z.py:1", "FINDING <severity: HIGH> <z.py:1>"])
def test_a_clean_reply_that_quotes_one_stays_clean(quoted):
    assert parse(f"The test holds\n{quoted}\nas data.\n\nSTATUS: NO FINDINGS\n") == ([], True)


@pytest.mark.parametrize(
    ("text", "read"),
    [
        ("Something is wrong.\n\nSTATUS: FINDINGS 1\n", 0),
        ("STATUS: FINDINGS 1\n", 0),
        ("FINDING 1\nsaid without a severity\n\nSTATUS: FINDINGS 1\n", 0),
        (_reply("FINDING HIGH a.py:1", declared=2), 1),
        (f"FINDING HIGH a.py:1\n{TEXT}\n", 1),
        (f"FINDING <severity: HIGH> <a.py:1>\n{TEXT}\n", 1),
        ("I thought about it.\n", 0),
        ("STATUS: NO FINDINGS\nSTATUS: FINDINGS 1\n", 0),
        ("STATUS: FINDINGS 2\nSTATUS: FINDINGS 1\nFINDING HIGH a.py:1\nbad\n", 1),
    ],
    ids=[
        "prose",
        "nothing",
        "no severity",
        "one of two",
        "no status",
        "no status, near",
        "none",
        "two that differ",
        "two sums",
    ],
)
def test_what_cannot_be_read_is_off_contract_and_what_can_is_kept(text, read):
    findings, on_contract = parse(text)
    assert not on_contract and len(findings) == read


def test_the_blocks_of_a_halved_piece_add_up():
    half = _reply("FINDING HIGH a.py:1")
    findings, on_contract = parse(f"{half}\n\n{_reply('FINDING LOW b.py:1')}")
    assert on_contract and len(findings) == 2
    assert parse(f"{half}\n\nSomething.\nSTATUS: FINDINGS 1\n")[1] is False
    assert parse(f"{half}\n\nSTATUS: NO FINDINGS\n") == parse(half)


def test_a_status_said_first_or_twice_is_read():
    first = parse(f"STATUS: FINDINGS 1\n\nFINDING <severity: HIGH> <a.py:1>\n{TEXT}\n")
    assert first[1] and [f.location for f in first[0]] == ["a.py:1"]
    assert parse(_reply("FINDING HIGH a.py:1") + "STATUS: FINDINGS 1\n")[1]


def test_a_half_that_says_its_status_first_is_counted():
    first = "STATUS: FINDINGS 1\nFINDING <severity: HIGH> <b.py:1>\nbad\n"
    findings, on_contract = parse(f"STATUS: NO FINDINGS\n\n{first}")
    assert on_contract and [f.location for f in findings] == ["b.py:1"]
    findings, on_contract = parse(f"{_reply('FINDING HIGH a.py:1')}\n\n{first}")
    assert on_contract and [f.location for f in findings] == ["a.py:1", "b.py:1"]


def _says(reply: str) -> str:
    """A reviewer that answers the piece with BADCHUNK with ``reply`` and the others with a pass."""
    text = reply.replace("\n", "\\n").replace("'", "")
    return f"case \"$in\" in *BADCHUNK*) printf '{text}';; *) echo 'STATUS: NO FINDINGS';; esac"


@pytest.mark.parametrize(
    ("reply", "read", "why"),
    [
        (_reply("FINDING HIGH f2.py:1", declared=2), 1, "2 finding(s) declared, 1 could be read"),
        (f"FINDING HIGH f2.py:1\n{TEXT}\n", 1, "no STATUS: block"),
        ("It is wrong.\nSTATUS: FINDINGS 1\n", 0, "1 finding(s) declared, 0 could be read"),
    ],
    ids=["one of two", "no status", "nothing readable"],
)
def test_the_piece_is_not_reviewed_and_its_findings_are_kept(tmp_path, reply, read, why):
    rev, _ = _command_reviewer(tmp_path, _says(reply), max_chunk_chars=150)
    res = review(rev, _three_files(bad=(2,)), "add three files")
    assert res.status == PARTIAL and res.reviewed == [1, 3]
    assert why in res.reason and "chunk 2/3" in res.reason
    assert [(f.chunk, f.location) for f in res.findings] == [(2, "f2.py:1")] * read
    assert all(f.digest for f in res.findings)


def test_the_only_piece_keeps_its_findings_too(tmp_path):
    rev, _ = _command_reviewer(tmp_path, _says(f"FINDING HIGH f1.py:1\n{TEXT}\n"))
    res = review(rev, _three_files(bad=(1,)), "add three files")
    assert res.status == PARTIAL and [f.location for f in res.findings] == ["f1.py:1"]


def test_a_bracketed_finding_is_a_finding_of_the_review(tmp_path):
    rev, _ = _command_reviewer(tmp_path, _says(_reply("FINDING <severity: HIGH> <f2.py:1>")), max_chunk_chars=150)  # fmt: skip
    res = review(rev, _three_files(bad=(2,)), "add three files")
    assert res.status == REVIEWED and [f.location for f in res.findings] == ["f2.py:1"]


@pytest.mark.parametrize(
    ("reply", "outcome", "kept"),
    [
        ("It is wrong.\\nSTATUS: FINDINGS 1\\n", "unavailable", 0),
        ("FINDING HIGH x.py:1\\nbad\\n\\nSTATUS: FINDINGS 2\\n", "partial", 1),
        ("FINDING <severity: HIGH> <x.py:1>\\nbad\\n\\nSTATUS: FINDINGS 1\\n", "failed", 1),
    ],
    ids=["nothing readable", "one of two", "bracketed"],
)
def test_the_gate_never_passes_on_it(repo, tmp_path, reply, outcome, kept):
    _setup(repo, tmp_path)
    cli = tmp_path / "fake-reviewer"
    cli.write_text(f"#!/bin/sh\ncat >/dev/null\nprintf '{reply}'\n")
    out = _review(repo)
    assert out.data["outcome"] == outcome, out.reason
    if kept:
        assert {f["location"] for f in _ev(repo)["chunk_findings"]} == {"x.py:1"}


def test_the_prompt_shows_no_form_that_must_not_be_copied():
    root = Path(__file__).resolve().parents[1]
    text = (root / "ddflow/templates/prompts/review_system.md").read_text()
    example = text[text.index("    FINDING ") :].partition("When there is nothing")[0]
    findings, on_contract = parse("\n".join(x[4:] for x in example.splitlines()) + "\n")
    assert on_contract and [f.location for f in findings] == ["path/to/file.py:42"]
    assert "FINDING <" not in text and "FINDINGS <" not in text
