"""XA-project-plugin-consent-route: the person-only consent route for the PROJECT plugin digest.

``ddflow hooks install --harness kilo|opencode`` is refused until a person approved the template
digest under ``project-plugin:<harness>``; ``lanes approve project-plugin:<harness>`` (CLI and
MCP, with the chat-attested ``--approval`` route for an agent) writes it, ``revoke-`` clears it.
"""

# ruff: noqa: F811 -- fixture imports intentionally share test parameter names

from __future__ import annotations

from pathlib import Path

import pytest
from lanes_fixture import Log
from test_lane_launch import tpl
from test_lane_native_auth import Rec
from test_lanes_approve_approval_route import (
    asked,
    ddflow,
    mcp,
    person_approves,
    proj,  # noqa: F401 -- shared fixture
)
from test_lanes_approve_approval_route import state as project_state

from ddflow.api.lane_views import lane_template_approve
from ddflow.api.setup import hooks_plugin
from ddflow.config import Config
from ddflow.core import outcome as O
from ddflow.core.handlers.asks import asks_of
from ddflow.infra.log import EventLog
from ddflow.services import approval, harnessreg
from ddflow.services.approvals import sites
from ddflow.services.lanes import launch_template as T
from ddflow.services.swarm import lanehooks as LH
from ddflow.services.swarm import projectplugin as PP


@pytest.fixture(autouse=True)
def _person_terminal(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    for name in ("DDFLOW_AGENT", *approval.HARNESS_MARKERS):
        monkeypatch.delenv(name, raising=False)


def _approve(rec: Rec, name: str) -> O.Outcome:
    return lane_template_approve(Path("/nonexistent"), name, Config(), rec, rec.state())


def _rec() -> Rec:
    base = Log()
    base.task("X-1", "src/a/*.py")
    return Rec(base)


def test_a_person_approves_and_revokes_the_project_plugin_digest():
    rec = _rec()
    assert PP.missing_consent("kilo", rec.state())
    got = _approve(rec, "project-plugin:kilo")
    assert got.ok and got.data["digest"] == PP.digest(), got.reason
    assert PP.missing_consent("kilo", rec.state()) == ""
    assert PP.missing_consent("opencode", rec.state())  # per harness
    # the lane-plugin and project-plugin consents are separate subjects
    assert LH.missing_consent("kilo", rec.state()) is not None
    revoked = _approve(rec, "revoke-project-plugin:kilo")
    assert revoked.ok and revoked.data["digest"] == PP.REVOKED
    assert PP.missing_consent("kilo", rec.state())
    assert _approve(rec, "project-plugin:kilo").ok  # a later grant of the current digest passes
    assert PP.missing_consent("kilo", rec.state()) == ""


def test_a_changed_template_digest_needs_approving_again(monkeypatch):
    rec = _rec()
    assert _approve(rec, "project-plugin:opencode").ok
    monkeypatch.setattr(PP, "TEMPLATE", PP.TEMPLATE + "\n// changed\n")
    assert PP.missing_consent("opencode", rec.state())


def test_a_later_other_digest_does_not_resurrect_revoked_bytes(monkeypatch):
    rec = _rec()
    assert _approve(rec, "project-plugin:kilo").ok
    assert _approve(rec, "revoke-project-plugin:kilo").ok
    monkeypatch.setattr(PP, "TEMPLATE", PP.TEMPLATE + "\n// second\n")
    assert _approve(rec, "project-plugin:kilo").ok
    assert PP.missing_consent("kilo", rec.state()) == ""
    monkeypatch.undo()
    assert PP.missing_consent("kilo", rec.state())


def test_an_agent_can_never_grant_directly():
    rec = _rec()
    with pytest.raises(approval.ApprovalRefused):
        PP.grant(rec, "kilo", requested_agent="impl-x")
    with pytest.raises(approval.ApprovalRefused):
        PP.revoke(rec, "kilo", requested_agent="impl-x")
    assert not [e for e in rec.log.events if e.kind == "approval.granted"]


def test_the_harness_must_be_named_and_known():
    rec = _rec()
    assert _approve(rec, "project-plugin:").exit == O.FAIL
    # a harness without a plugin-style hooks descriptor has no project plugin to consent to
    bad = _approve(rec, "project-plugin:claude")
    assert bad.exit == O.REFUSED
    assert not [e for e in rec.log.events if e.kind == "approval.granted"]


def test_the_refusal_of_hooks_install_names_the_exact_command():
    why = PP.missing_consent("kilo", None)
    assert "ddflow lanes approve project-plugin:kilo" in why
    assert "revoke-project-plugin:kilo" in why
    assert PP.digest() in why


def test_agent_request_is_attested_through_chat_on_cli_and_mcp(proj, capsys):
    code, out, err = ddflow(
        proj,
        capsys,
        "--agent",
        "impl-x",
        "lanes",
        "approve",
        "project-plugin:kilo",
        "--approval",
        "request",
    )
    assert code == 3, (out, err)
    ask_id = asked(err)
    row = asks_of(project_state(proj))[ask_id]
    assert row["verb"] == PP.VERB_CONSENT
    assert PP.digest() in row["text"] and PP.FILE_NAME in row["text"]
    assert PP.consent_diff().splitlines()[-1].strip() in row["text"]
    assert not [
        e
        for e in EventLog(proj, "probe").read_all()
        if e.kind == "approval.granted" and e.subject == PP.consent_subject("kilo")
    ]

    text, refused = mcp(proj, view="approve", lane="project-plugin:kilo", approval=ask_id)
    assert refused, text  # not yet answered
    assert person_approves(proj, ask_id) == 0
    text, refused = mcp(proj, view="approve", lane="project-plugin:kilo", approval=ask_id)
    assert not refused, text
    grant = [e for e in EventLog(proj, "probe").read_all() if e.kind == "approval.granted"][-1]
    assert grant.subject == PP.consent_subject("kilo")
    assert grant.data["digest"] == PP.digest() and grant.data["proxy"]["ask"] == ask_id
    assert PP.missing_consent("kilo", project_state(proj)) == ""
    _t, refused = mcp(proj, view="approve", lane="project-plugin:kilo", approval=ask_id)
    assert refused  # single use


def test_an_ask_for_revoke_is_a_different_act_from_the_grant(proj):
    text, refused = mcp(proj, view="approve", lane="project-plugin:kilo", approval="request")
    assert refused
    ask = asked(text)
    assert person_approves(proj, ask) == 0
    text, refused = mcp(proj, view="approve", lane="revoke-project-plugin:kilo", approval=ask)
    assert refused, text  # the grant's approval cannot be spent on a revoke


def test_hooks_install_is_refused_then_allowed_by_the_consent(proj):
    h = harnessreg.get("kilo")
    refused = hooks_plugin.apply(proj, h, "install")
    assert refused.exit == O.REFUSED
    assert "ddflow lanes approve project-plugin:kilo" in refused.reason
    log = EventLog(proj, "operator")
    assert lane_template_approve(
        proj, "project-plugin:kilo", Config.load(proj), log, project_state(proj)
    ).ok
    assert hooks_plugin.apply(proj, h, "install").ok
    assert lane_template_approve(
        proj, "revoke-project-plugin:kilo", Config.load(proj), log, project_state(proj)
    ).ok
    assert hooks_plugin.apply(proj, h, "install").exit == O.REFUSED


def test_prefixes_are_reserved_and_the_verbs_join_the_catalog():
    for name in ("project-plugin:kilo", "revoke-project-plugin:kilo"):
        assert any("reserved" in p for p in T.problems(tpl(name=name))), name
    for verb, command in (
        (PP.VERB_CONSENT, "ddflow lanes approve project-plugin:<harness> --approval request|ID"),
        (
            PP.VERB_REVOKE,
            "ddflow lanes approve revoke-project-plugin:<harness> --approval request|ID",
        ),
    ):
        assert sites.BY_VERB[verb].command == command
        assert sites.BY_VERB[verb].tier == sites.T2
    assert len({PP.VERB_CONSENT, PP.VERB_REVOKE, LH.VERB_CONSENT, LH.VERB_REVOKE}) == 4


def test_an_ask_made_for_one_digest_cannot_be_spent_after_the_template_changed(proj, monkeypatch):
    text, refused = mcp(proj, view="approve", lane="project-plugin:kilo", approval="request")
    assert refused
    ask = asked(text)
    assert person_approves(proj, ask) == 0
    monkeypatch.setattr(PP, "TEMPLATE", PP.TEMPLATE + "\n// edited after the person looked\n")
    text, refused = mcp(proj, view="approve", lane="project-plugin:kilo", approval=ask)
    assert refused, text
    assert PP.missing_consent("kilo", project_state(proj))  # nothing was recorded
