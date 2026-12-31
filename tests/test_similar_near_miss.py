"""B-similar-hides-near-miss: an empty floor result must show the nearest open records."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _templates import installed_project
from conftest import run_cli

QUERY = "a delta review round reports code from earlier commits as missing"
DELTA_REVIEW_BUG = (
    "A delta review round presents only the delta's files as the whole change, "
    "so reviewers report earlier commits' code as missing"
)
BELOW_FLOOR = "below the limit, check by eye; use --floor"


def _bug(repo, ident: str, summary: str) -> None:
    code, _out, err = run_cli(
        repo, "bug", "found", "--id", ident, "--summary", summary, "--no-task"
    )
    assert code == 0, err


def test_delta_review_near_miss_is_listed_without_changing_the_add_policy(repo, monkeypatch):
    """The original report scored 0.49 against a 0.50 floor. Recreate that relationship
    from the matcher's own score so this stays exact if the tokenizer changes."""
    monkeypatch.delenv("DDFLOW_DEDUPE_ON_MATCH", raising=False)
    installed_project(repo)
    run_cli(repo, "config", "dedupe.on_match", "ask")
    run_cli(repo, "config", "dedupe.ask_threshold", "1.0")
    _bug(repo, "Be9f860d946", DELTA_REVIEW_BUG)

    code, out, err = run_cli(repo, "--json", "similar", QUERY, "--kind", "bug", "--floor", "0")
    assert code == 0, err
    probe = json.loads(out)
    assert [r["id"] for r in probe] == ["Be9f860d946"], probe
    score = probe[0]["score"]
    floor = min(1.0, score + 0.01)
    assert 0 < score < floor
    run_cli(repo, "config", "dedupe.show_floor", f"{floor:.6f}")

    code, out, err = run_cli(repo, "similar", QUERY, "--kind", "bug")
    assert code == 0, err
    assert "Be9f860d946" in out
    assert "below the limit, check by eye" in out
    assert "--floor" in out

    code, out, err = run_cli(repo, "--json", "similar", QUERY, "--kind", "bug")
    assert code == 0, err
    rows = json.loads(out)
    assert len(rows) == 1
    assert rows[0]["id"] == "Be9f860d946"
    assert rows[0]["state"] == "open"
    assert rows[0]["score"] == score
    assert BELOW_FLOOR in rows[0]["flags"]

    # This is a read-only fallback, not a lower duplicate threshold: an addition above
    # the show floor but below the ask threshold still proceeds without a --new answer.
    addition = DELTA_REVIEW_BUG + " postmortem"
    code, out, err = run_cli(repo, "--json", "similar", addition, "--kind", "bug", "--floor", "0")
    assert code == 0, err
    add_score = json.loads(out)[0]["score"]
    assert floor <= add_score < 1.0, (floor, add_score)
    code, _out, err = run_cli(
        repo, "bug", "found", "--id", "B-distinct", "--summary", addition, "--no-task"
    )
    assert code == 0, err

    # The below-floor fallback is read-only too: its original query still adds cleanly.
    _bug(repo, "B-below-floor", QUERY)


def test_fallback_is_open_only_best_first_and_bounded_to_three(repo):
    installed_project(repo)
    run_cli(repo, "config", "dedupe.show_floor", "1.0")
    for i in range(4):
        _bug(repo, f"B-open-{i}", f"delta review earlier commits open record {i}")
    _bug(repo, "B-closed", "delta review earlier commits closed record")
    code, _out, err = run_cli(
        repo,
        "bug",
        "invalid",
        "B-closed",
        "--reason",
        "fixture: not a defect",
        "--evidence",
        "fixture for open-only filtering",
    )
    assert code == 0, err

    code, out, err = run_cli(
        repo, "--json", "similar", "delta review earlier commits", "--kind", "bug"
    )
    assert code == 0, err
    rows = json.loads(out)
    assert len(rows) == 3
    assert {r["id"] for r in rows} <= {f"B-open-{i}" for i in range(4)}
    assert all(r["state"] == "open" for r in rows)
    assert [r["score"] for r in rows] == sorted((r["score"] for r in rows), reverse=True)
    assert all(BELOW_FLOOR in r["flags"] for r in rows)

    # The fallback is capped at three, and still honors the existing display-count knob.
    run_cli(repo, "config", "dedupe.max_candidates", "1")
    code, out, err = run_cli(
        repo, "--json", "similar", "delta review earlier commits", "--kind", "bug"
    )
    assert code == 0, err
    one = json.loads(out)
    assert [r["id"] for r in one] == [rows[0]["id"]]
