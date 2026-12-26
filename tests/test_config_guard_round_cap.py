"""D-skip-at-round-cap-default: with the round-cap skip rule on by default, an agent must not
reach the cap sooner by lowering [review].max_rounds, nor change any [approvals] setting,
without a person's approval. Judged on the parsed config before and after the write (lesson
L9a27de2cbe), so no spelling of the edit gets through."""

from __future__ import annotations

import tomllib

import pytest

from ddflow.services import configwrite as CW
from ddflow.services.approvals import config_guard as AG

AGENT = "probe-agent"


def _file(repo, layer):
    base = repo / ".ddflow" if layer == "file" else repo / ".ddflow" / "local"
    return base / "config.toml"


def _seed(repo, layer, text):
    path = _file(repo, layer)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")


def _text(repo, layer):
    path = _file(repo, layer)
    return path.read_text("utf-8") if path.exists() else ""


def _pairs(key, raw):
    return CW.SetPairs([(key, CW.Spelled(raw))])


def _agent(repo, edit, layer="file"):
    return CW.apply_edit(repo, edit, layer=layer, person=False, agent=AGENT)


LOWERING = {
    "set": _pairs("review.max_rounds", "1"),
    "block": CW.Block("[review]\nmax_rounds = 1\n"),
    "appended": CW.AppendText("[review]\nmax_rounds = 1\n"),
}


@pytest.mark.parametrize("layer", ["file", "local"])
@pytest.mark.parametrize("name", sorted(LOWERING))
def test_no_spelling_lowers_max_rounds_for_an_agent(repo, name, layer):
    """The shipped default is 2: every spelling that brings it to 1 is refused."""
    res = _agent(repo, LOWERING[name], layer)
    assert isinstance(res.error, CW.KeyRefused), res
    assert "review.max_rounds" in res.error
    assert _text(repo, layer) == ""


def test_changing_a_project_value_is_refused_either_way(repo):
    """Lower reaches the skip rule sooner; higher skips the extra-round approvals the operator
    gives one at a time (their answer Qc2b66dc53e; raising was free before it)."""
    _seed(repo, "file", "[review]\nmax_rounds = 4\n")
    assert isinstance(_agent(repo, _pairs("review.max_rounds", "3")).error, CW.KeyRefused)
    assert tomllib.loads(_text(repo, "file"))["review"]["max_rounds"] == 4
    for more in ("5", "0"):  # 0 = unlimited
        raised = _agent(repo, _pairs("review.max_rounds", more)).error
        assert isinstance(raised, CW.KeyRefused) and "--approval request" in raised, raised
    assert tomllib.loads(_text(repo, "file"))["review"]["max_rounds"] == 4
    assert _agent(repo, _pairs("review.max_rounds", "4")).error == ""  # as it stands: no change


def test_what_happens_past_the_cap_is_the_operators_too(repo):
    refused = _agent(repo, _pairs("review.on_exceed", "warn")).error
    assert isinstance(refused, CW.KeyRefused) and "review.on_exceed" in refused, refused
    assert CW.apply_edit(repo, _pairs("review.on_exceed", "warn"), person=True).error == ""


def test_dropping_a_raised_project_value_back_to_the_default_is_lowering():
    """Judged on the values in force: a file that stops setting 4 falls back to the default 2."""
    held = {"review": {"max_rounds": 4}}
    problem = AG.problem(held, {}, effective=(held, {"review": {"max_rounds": 2}}))
    assert "review.max_rounds" in problem


@pytest.mark.parametrize("value", [True, 2.5, "3", -1])
def test_a_value_of_no_known_direction_counts_as_lowering(value):
    assert "review.max_rounds" in AG.problem(
        {"review": {"max_rounds": 4}}, {"review": {"max_rounds": value}}
    )


def test_a_person_and_an_approved_agent_may_lower_it(repo):
    assert CW.apply_edit(repo, _pairs("review.max_rounds", "1"), person=True).error == ""
    _seed(repo, "file", "[review]\nmax_rounds = 3\n")
    approved = CW.apply_edit(
        repo, _pairs("review.max_rounds", "1"), person=False, agent=AGENT, approved=True
    )
    assert approved.error == "", approved.error


@pytest.mark.parametrize(
    "key,raw",
    [
        ("approvals.use_ttl_s", "86400"),
        ("approvals.auto_request", "false"),
        ("approvals.reason_chars", "10"),
        ("approvals.min_digest_chars", "4"),
        ("approvals.expiry_warn_s", "5"),
        ("approvals.transcript_dirs", '["/tmp/x"]'),
        ("approvals.policy", '["skip_exhausted_rounds_triaged"]'),
        ("approvals.policy", "[]"),
        ("approvals.policy_unfixed_severities", '["critical"]'),
        ("approvals.policy_test_gate", '"ci"'),
    ],
)
def test_every_approvals_setting_needs_a_person(repo, key, raw):
    res = _agent(repo, _pairs(key, raw))
    assert isinstance(res.error, CW.KeyRefused), (key, res)
    assert key in res.error
    assert _text(repo, "file") == ""


def test_an_unknown_approvals_key_is_a_change_too():
    assert "approvals.someday_knob" in AG.agent_problem({}, {"approvals": {"someday_knob": 1}})


def test_the_tightening_directions_stay_free(repo):
    """Turning harness answers off and forbidding typed chat only tighten."""
    assert _agent(repo, _pairs("approvals.accept_harness", "false")).error == ""
    assert _agent(repo, _pairs("approvals.forbid_chat_for_t3", "true")).error == ""


def test_other_review_knobs_stay_agent_writable(repo):
    assert _agent(repo, _pairs("review.partial_min_share", "0.75")).error == ""
