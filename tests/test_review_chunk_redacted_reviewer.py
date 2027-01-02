"""B513ac2af71: a reviewer at a private address has its name hidden in the log, so `ddflow review
--chunk N` looked for a reviewer called `[REDACTED:name]`, found none, and a round that had lost one
piece was paid again in full. The record keeps the reviewer's fingerprint, which says who it was."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from test_review_rechunk import OK, THREE, _bad_chunk, _gate, _setup

import ddflow.api.review as api
from ddflow.api.review import second as SD
from ddflow.services import reviewer_trust as RT
from ddflow.services.two_models import is_redacted


def _at_a_private_address(repo: Path) -> None:
    """The log does not repeat the name of such a reviewer (B8ef0d325ed)."""
    shared = repo / ".ddflow/config.toml"
    head, mark, entry = shared.read_text().partition("[[reviewer]]")
    shared.write_text(head)
    local = repo / ".ddflow/local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "reviewers.toml").write_text(
        (mark + entry).replace(
            'name = "fake"', 'name = "fake-of-mine"\nbase_url = "http://127.0.0.1:9/v1"'
        )
    )


@pytest.fixture
def partial(repo, tmp_path):
    """A recorded round that lost one piece, by a reviewer whose name the log hides."""
    tmp = _setup(repo, tmp_path, THREE)
    _at_a_private_address(repo)
    first = api.review(repo, gate="critic", item="T1")
    assert first.data["outcome"] == "partial", first.reason
    assert is_redacted(_gate(repo).evidence["reviewer"]), "else this tests nothing"
    (tmp / "flaky").unlink()
    return tmp


def test_the_lost_piece_is_reviewed_by_the_reviewer_of_the_round(repo, partial):
    before = (partial / "seen.txt").read_text().count("=====")
    out = api.review(repo, gate="critic", item="T1", chunks=[_bad_chunk(repo)])
    assert out.exit == OK and out.data["outcome"] == "passed", out.reason
    assert (partial / "seen.txt").read_text().count("=====") - before == 1, "one piece, not three"
    assert _gate(repo).evidence["unreviewed"] == []
    shards = (repo / ".ddflow/events").glob("*.jsonl")
    assert not any("fake-of-mine" in x.read_text() for x in shards), "the name stays out of the log"


def test_another_reviewer_does_not_finish_it(repo, partial):
    """Same place in the settings, another model: another reader, so the round is not its own."""
    local = repo / ".ddflow/local/reviewers.toml"
    local.write_text(local.read_text().replace("gemini-2.5-pro", "gemini-3.5-pro"))
    out = api.review(repo, gate="critic", item="T1", chunks=[_bad_chunk(repo)])
    assert out.exit != OK and "run the full review" in out.reason
    assert "[REDACTED" not in out.reason, "a mark is no name to look for"


def _rev(name: str, model: str) -> SimpleNamespace:
    return SimpleNamespace(
        name=name, kind="openai", base_url="http://x", model=model, family="f", command=""
    )


def test_who_recorded_is_known_by_name_or_else_by_fingerprint():
    one, two = _rev("one", "m1"), _rev("two", "m2")
    found = lambda **ev: RT.who_recorded(ev, [one, two])  # noqa: E731
    assert found(reviewer="two") is two
    assert found(reviewer="[REDACTED:name]", reviewer_digest=RT.digest(two)) is two
    assert found(reviewer="[REDACTED:name]", reviewer_digest="") is None
    assert found(reviewer="gone", reviewer_digest="0" * 16) is None and found() is None


def test_the_other_gates_model_is_known_by_fingerprint_too():
    """The rule that two gates use two models reads the same record."""
    one = _rev("one", "m1")
    rec = SimpleNamespace(
        evidence={"reviewer": "[REDACTED:name]", "reviewer_digest": RT.digest(one)}
    )
    assert SD._named("[REDACTED:name]", rec, [one]) == "m1"
