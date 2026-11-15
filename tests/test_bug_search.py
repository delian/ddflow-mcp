"""`ddflow bug search`: full-text search of bug text, the dedupe-before-filing loop.

Bug B86b90e25b4: `ddflow bug list --match` only substring-matches the bug ID or TITLE,
not the body/summary, scope, globs or tags, and `ddflow bug search` was "not a command"
(a hard argparse error). An agent that must answer "is there already a bug about this
symptom?" before filing a new one (the rule: record a bug only if it is not a duplicate)
therefore guessed and filed duplicates. `bug search` closes the loop: a case-insensitive
full-text match over summary + title + scope + globs + tags, beside `bug list` and
`bug dedupe`.

The regression test fails against the unfixed code two ways: `ddflow bug search` is not a
command at all, and the summary-only term a match needs is invisible to `--match`.
"""

from __future__ import annotations

import json

from conftest import run_cli

from ddflow.api.knowledge import bugs as KB


def _seed(repo):
    """B1 carries a term that appears ONLY in its summary (not id "B1", title, scope,
    globs or tags); B2 does not carry it anywhere."""
    run_cli(repo, "init")
    run_cli(
        repo,
        "bug",
        "found",
        "--id",
        "B1",
        "--no-task",
        "--title",
        "gate runner stall",
        "--scope",
        "ddflow",
        "--globs",
        "ddflow/services/gates/runner.py",
        "--tags",
        "ci,flaky",
        "--summary",
        "the orchestrator deadlocks on an inbound claim under load",
    )
    run_cli(
        repo,
        "bug",
        "found",
        "--id",
        "B2",
        "--no-task",
        "--summary",
        "unrelated plain bug",
    )


def test_bug_search_matches_a_summary_only_term(repo):
    """The whole point: a term that is in the bug BODY but in neither its id nor its
    title (so `bug list --match deadlocks` misses it) is found by `bug search`."""
    _seed(repo)
    code, out, err = run_cli(repo, "bug", "search", "deadlocks", "--json")
    assert code == 0, (out, err)
    body = json.loads(out)
    ids = [r["id"] for r in body["rows"]]
    assert "B1" in ids
    b1 = next(r for r in body["rows"] if r["id"] == "B1")
    assert "summary" in b1["matched"]
    assert "B2" not in ids


def test_bug_search_is_case_insensitive(repo):
    _seed(repo)
    code, out, err = run_cli(repo, "bug", "search", "DEADLOCKS", "--json")
    assert code == 0, (out, err)
    assert "B1" in [r["id"] for r in json.loads(out)["rows"]]


def test_bug_search_matches_a_title_only_term(repo):
    """A term that lives ONLY in the title (not id, summary, scope, globs or tags) matches,
    so the title field is part of the haystack like the other four."""
    _seed(repo)
    code, out, err = run_cli(repo, "bug", "search", "stall", "--json")
    assert code == 0, (out, err)
    b1 = next(r for r in json.loads(out)["rows"] if r["id"] == "B1")
    assert "title" in b1["matched"]


def test_bug_search_matches_scope_globs_and_tags(repo):
    """The fields `--match` never reads: a tag-only, a glob-only and a scope-only term all
    match, each row saying which fields held the needle."""
    _seed(repo)

    code, out, err = run_cli(repo, "bug", "search", "flaky", "--json")
    assert code == 0, (out, err)
    b1 = next(r for r in json.loads(out)["rows"] if r["id"] == "B1")
    assert "tags" in b1["matched"]

    code, out, err = run_cli(repo, "bug", "search", "gates/runner", "--json")
    assert code == 0, (out, err)
    b1 = next(r for r in json.loads(out)["rows"] if r["id"] == "B1")
    assert "globs" in b1["matched"]

    # scope-only: "project" is B2's default scope, and is in none of B1's fields
    # (B1 is filed --scope ddflow and its globs spell only the runner path).
    code, out, err = run_cli(repo, "bug", "search", "project", "--json")
    assert code == 0, (out, err)
    b2 = next(r for r in json.loads(out)["rows"] if r["id"] == "B2")
    assert "scope" in b2["matched"]
    assert "B1" not in [r["id"] for r in json.loads(out)["rows"]]


def test_bug_search_returns_an_empty_answer_when_no_bug_matches(repo):
    """A miss is a successful empty answer (exit 0), never 'nothing to do': the dedupe
    answer is 'no duplicate', and the empty row shape is what a `--json` caller branches
    on. An agent that exits on a non-zero code would otherwise re-fail the very loop this
    command closes."""
    _seed(repo)
    code, out, err = run_cli(repo, "bug", "search", "zebra-nope", "--json")
    assert code == 0, (out, err)
    body = json.loads(out)
    assert body["total"] == 0
    assert body["rows"] == []


def test_bug_search_normalizes_whitespace_in_needle_and_fields(repo):
    """Whitespace collapses the SAME way on both sides, so neither a messy query nor a
    messy stored field misses: the needle is normalized in `bug_search` (exercised through
    the CLI), and each field is normalized in `_bug_search_matched` (a newline/many-space
    field still matches a normalised needle)."""
    _seed(repo)
    code, out, err = run_cli(repo, "bug", "search", "orchestrator   deadlocks", "--json")
    assert code == 0, (out, err)
    assert "B1" in [r["id"] for r in json.loads(out)["rows"]]

    from types import SimpleNamespace as _NS

    from ddflow.api.knowledge.bug_list import _bug_search_matched

    b = _NS(summary="foo\nbar   baz", title="", scope="project", globs=[], tags=[])
    assert _bug_search_matched(b, "foo bar baz") == ["summary"]


def test_bug_search_api_exposes_the_same_read(repo):
    """The API behind `bug search` (the record store `bug list`/`bug dedupe` fold) is the
    same function both surfaces call, so the CLI and the MCP tool cannot drift."""
    _seed(repo)
    out = KB.bug_search(repo, "deadlocks")
    assert out.exit == 0
    assert "B1" in [r["id"] for r in out.data["rows"]]
