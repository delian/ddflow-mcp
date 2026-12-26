"""B-window-option-hides-scope: the 24-hour choice said it pre-authorises "the generic T2 class". The
person choosing has to read what that is: which acts, by whom, for how long, how often, and the way out."""

# ruff: noqa: F811 -- the fixtures are imported, then named as parameters

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
from conftest import run_cli
from test_approvals_harness import (  # noqa: F401 -- fixtures, used by name
    _answered,
    _asked,
    _file,
    _transcript,
    cfg,
    log,
)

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
    assert set(WC.ALLOWS) == set(PO.RULES)  # any rule: a machine's own list may name each
    text = WC.description(Config())
    for rule in WC.WINDOW_CHOICE_POLICY:
        assert PO.RULES[rule].verb in text, rule
    assert "never over a check that failed" in text  # complete_unavailable's own guard
    assert "whose lease has run out" in text  # claim_unavailable: never a live holder


def test_the_numbers_are_the_projects_own(cfg):
    cfg.approvals.policy_max_uses, cfg.approvals.policy_unavailable_runs = 7, 5
    text = WC.description(cfg)
    assert (
        "at most 7 times for the same item and target" in text
        and "could not be reached 5 times" in text
    )


def test_an_act_outside_the_projects_scope_is_not_claimed(cfg):
    """`standing_verbs` narrows the window: a rule whose verb is not listed never fires."""
    cfg.approvals.standing_verbs = ["gate.skip.failed_review"]
    text = WC.description(cfg)
    assert "skip a failed review" in text
    assert "claim.force" not in text and "complete an item" not in text


def _chosen(log, cfg, repo) -> None:
    """The person picks the 24-hour choice, and the lane attests it."""
    row = _file(log, cfg)
    pick = _answered(row["text"], H.window_label(row["id"]))
    _transcript(cfg, "s1", [_asked(row["text"]), pick])
    ok, message = H.attest(log, cfg, row["id"], repo=repo)
    assert ok, message


def _rules_said(text: str) -> set[str]:
    return {r for r, words in WC.ALLOWS.items() if words.split("{")[0].split(" (")[0] in text}


@pytest.mark.parametrize("own", [None, ["claim_unavailable", "pins_regenerate"], []])
def test_it_claims_the_rules_that_are_on_after_the_choice(log, cfg, repo, own):
    """A machine's own list wins over the one the choice writes, so that list is what it says."""
    run_cli(repo, "init")
    if own is not None:
        local = repo / ".ddflow" / "local" / "config.toml"
        local.parent.mkdir(parents=True, exist_ok=True)
        verbs = ["claim.force", "complete.force", "pins.regenerate", "gate.skip.failed_review"]
        local.write_text(
            f"[approvals]\npolicy = {own}\nstanding_verbs = {verbs}\n".replace("'", '"')
        )
    said = _rules_said(WC.description(Config.load(repo)))
    _chosen(log, cfg, repo)
    now = Config.load(repo)
    fires = {r for r in now.approvals.policy if PO.RULES[r].verb in now.approvals.standing_verbs}
    assert said == fires


@pytest.mark.parametrize("own", [None, ["claim_unavailable"]])
def test_the_way_out_it_names_leaves_no_rule_on(log, cfg, repo, monkeypatch, own):
    """Run as printed, in the layer that wins; revoking is refused once the approval is spent."""
    run_cli(repo, "init")
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    if own is not None:
        code, out, err = run_cli(repo, "config", "--set", "approvals.policy", *own, "--local")
        assert code == 0, out + err
    _chosen(log, cfg, repo)
    text = WC.description(Config.load(repo))
    (command,) = re.findall(r"`(ddflow config [^`]*)`", text)
    assert Config.load(repo).approvals.policy
    code, out, err = run_cli(repo, *shlex.split(command)[1:])
    assert code == 0, out + err
    assert Config.load(repo).approvals.policy == []
    assert "revoke" not in text


def test_a_list_held_in_the_environment_is_emptied_there(log, cfg, repo, monkeypatch):
    """No settings command beats the variable. Taking it away would uncover the list the choice has
    just written, which may allow more: it has to be set to an empty list."""
    run_cli(repo, "init")
    monkeypatch.setenv("DDFLOW_APPROVALS_POLICY", "claim_unavailable")
    text = WC.description(Config.load(repo))
    assert _rules_said(text) == {"claim_unavailable"} and "ddflow config" not in text
    _chosen(log, cfg, repo)
    assert Config.load(repo).approvals.policy == ["claim_unavailable"]
    ((name, value),) = re.findall(r"`(DDFLOW_\w+)=([^`]*)`", text)
    monkeypatch.setenv(name, *shlex.split(value))
    assert Config.load(repo).approvals.policy == []
    monkeypatch.delenv(name)
    assert len(Config.load(repo).approvals.policy) > 1  # what taking it away would have done


def test_it_stays_short_enough_to_be_read(cfg):
    text = WC.description(cfg)
    assert text.startswith("Approve this command.") and len(text) < 1100


def test_the_guide_gives_the_same_ways_out():
    guide = " ".join(
        (Path(WC.__file__).parents[3] / "docs/ddflow/approvals.md").read_text().split()
    )
    for way in ("--set approvals.policy '[]'`", "`--local`", "`DDFLOW_APPROVALS_POLICY='[]'`"):
        assert way in guide, way
