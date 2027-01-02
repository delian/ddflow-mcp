"""`ddflow approve ITEM GATE --approval request` by an agent does not contradict itself (B3413fb6a8c).

On a person-only baseline-red partial the agent's `approve ... --approval request` FILED a
request and, in the same output, said "Do NOT request an approval: fix what it names". The
complete path had the same contradiction (B-complete-refusal-contradicts-approval-advice). The
filed request now reads as filed: the reply names it, and the remedy that needs no person (fix
and re-run the gate) follows without telling the agent not to do what it just did.
"""

from __future__ import annotations

from conftest import run_cli
from test_accept_partial_gate import _partial_item

OK = 0


def test_a_filed_request_is_not_followed_by_do_not_request(repo) -> None:
    _partial_item(repo)
    code, out, err = run_cli(
        repo, "approve", "T1", "unit_tests", "--approval", "request", agent="bot"
    )
    text = out + err
    assert code != OK, text
    assert "Q" in text and "request" in text, text
    assert "Do NOT request an approval" not in text, text
    assert "gate run T1 unit_tests" in text, text  # the route that needs no person


def test_without_a_request_the_refusal_still_steers_away_from_one(repo) -> None:
    _partial_item(repo)
    run_cli(repo, "release", "T1")  # its claimer's lease would stop another agent first
    code, out, err = run_cli(repo, "complete", "T1", agent="bot")
    assert code != OK, out + err
    assert "Do NOT request an approval" in out + err


def test_the_auto_filed_ask_is_named_too(repo) -> None:
    _partial_item(repo)
    code, out, err = run_cli(repo, "approve", "T1", "unit_tests", agent="bot")
    text = out + err
    assert code != OK, text
    assert "waits for a person" in text and "Do NOT request an approval" not in text, text


def test_a_failed_spend_of_an_unknown_id_is_not_called_a_waiting_request(repo) -> None:
    _partial_item(repo)
    code, out, err = run_cli(
        repo, "approve", "T1", "unit_tests", "--approval", "Qmissing", agent="bot"
    )
    text = out + err
    assert code != OK, text
    assert "Qmissing waits for a person" not in text, text
    assert "Do NOT request an approval" in text, text
