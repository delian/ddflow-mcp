"""B-window-option-hides-scope: the 24-hour choice said it pre-authorises "the generic T2 class". The
person choosing has to read what that is: which acts, by whom, for how long, how often, and the way out."""

# ruff: noqa: F811 -- the fixtures are imported, then named as parameters

from __future__ import annotations

import re
import shlex

from conftest import run_cli
from test_approvals_harness import _file, _state, cfg, log  # noqa: F401 -- fixtures, used by name

from ddflow.config import Config
from ddflow.services.approvals import harness as H
from ddflow.services.approvals import policy as PO
from ddflow.services.approvals import window_choice as WC


def _said(log, cfg) -> str:
    row = _file(log, cfg)
    (q,) = H.payload(row, cfg)["questions"]
    (option,) = [o for o in q["options"] if o["label"] == H.window_label(row["id"])]
    return option["description"]


def test_the_choice_says_what_it_allows_for_whom_and_how_long(log, cfg):
    text = _said(log, cfg)
    for must in (
        "24 hours",
        "every agent",
        "without asking you",
        "take over an item",
        "complete an item",
        "skip a failed review",
        "tests that already fail on the base",
    ):
        assert must in text, must
    assert "T2" not in text and "generic" not in text and "standing_window_s" not in text


def test_every_rule_it_switches_on_is_said_with_its_command():
    """A rule added to the choice cannot ship without its words, and the words keep its limits."""
    assert set(WC.ALLOWS) == set(WC.WINDOW_CHOICE_POLICY)
    text = WC.description(Config())
    for rule in WC.WINDOW_CHOICE_POLICY:
        assert PO.RULES[rule].verb in text, rule
    assert "never over a check that failed" in text  # complete_unavailable's own guard
    assert "whose lease has run out" in text  # claim_unavailable: never a live holder


def test_the_numbers_are_the_projects_own(cfg):
    cfg.approvals.policy_max_uses, cfg.approvals.policy_unavailable_runs = 7, 5
    text = WC.description(cfg)
    assert "at most 7 times for one item" in text and "could not be reached 5 times" in text


def test_an_act_outside_the_projects_scope_is_not_claimed(cfg):
    """`standing_verbs` narrows the window: a rule whose verb is not listed never fires."""
    cfg.approvals.standing_verbs = ["gate.skip.failed_review"]
    text = WC.description(cfg)
    assert "skip a failed review" in text
    assert "claim.force" not in text and "complete an item" not in text


def test_the_way_out_it_names_closes_the_window(log, cfg, repo, monkeypatch):
    """Revoking is refused once the approval is spent, so that is not the way it may name."""
    run_cli(repo, "init")
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    (command,) = re.findall(r"`(ddflow config [^`]*)`", WC.description(cfg))
    code, out, err = run_cli(repo, "config", "--set", "approvals.policy", "accept_baseline_red")
    assert code == 0, out + err
    assert Config.load(repo).approvals.policy == ["accept_baseline_red"]
    code, out, err = run_cli(repo, *shlex.split(command)[1:])
    assert code == 0, out + err
    assert Config.load(repo).approvals.policy == []
    assert "revoke" not in WC.description(cfg)


def test_a_rule_that_is_on_already_is_not_hidden(cfg):
    """An open window wakes every standing rule that is on, not only those the choice adds."""
    assert "skip_exhausted_rounds_triaged" in WC.description(cfg)  # shipped on
    cfg.approvals.policy = []
    assert "Other standing rules" not in WC.description(cfg)


def test_it_stays_short_enough_to_be_read(cfg):
    text = WC.description(cfg)
    assert text.startswith("Approve this command.") and len(text) < 1100
