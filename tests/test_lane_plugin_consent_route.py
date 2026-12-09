"""B7e65affef3: person-only, digest-bound lane-plugin consent and safe spawn refusals.

All launch boundaries are fakes. No plugin or real harness process is executed.
"""

# ruff: noqa: F811 -- fixture imports intentionally share test parameter names

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import run_cli
from lanes_fixture import Log
from test_lane_launch import grant, request, tpl, tree  # noqa: F401 -- shared fixture
from test_lane_native_auth import Rec
from test_lanes_approve_approval_route import (
    asked,
    ddflow,
    mcp,
    person_approves,
    proj,  # noqa: F401 -- shared fixture
)
from test_lanes_approve_approval_route import state as project_state

from ddflow.api import spawn as spawn_api
from ddflow.api import spawn_run
from ddflow.api.lane_views import lane_template_approve
from ddflow.config import Config
from ddflow.core import outcome as O
from ddflow.core.digest import content_digest
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra import paths
from ddflow.infra.log import EventLog
from ddflow.services import approval, harnessreg
from ddflow.services.approvals import sites
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import launch_template as T
from ddflow.services.swarm import lanehooks as LH
from ddflow.services.swarm import lanehooks_plugin as PL
from ddflow.surfaces import cli


@pytest.fixture(autouse=True)
def _person_terminal_and_isolated_git(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    for name in ("DDFLOW_AGENT", *approval.HARNESS_MARKERS):
        monkeypatch.delenv(name, raising=False)


def _template_log(t: T.Template, *, plugin: bool = False) -> Rec:
    base = Log()
    base.task("X-1", "src/a/*.py")
    grant(base, t.subject, t.digest())
    if plugin:
        grant(base, LH.consent_subject(t.harness), PL.digest())
    return Rec(base)


def _person_approve(rec: Rec, name: str) -> O.Outcome:
    return lane_template_approve(Path("/nonexistent"), name, Config(), rec, rec.state())


class StartBoundary:
    def __init__(self) -> None:
        self.calls = 0
        self.handle = SimpleNamespace(iolog=None)

    def __call__(self, req, t, driver, spec):
        self.calls += 1
        return self.handle, contextlib.ExitStack()


def test_b7e65affef3_refusal_command_parses_and_agent_request_previews_the_real_diff(proj, capsys):
    ns = cli.build_parser().parse_args(["lanes", "approve", "plugin:kilo", "--approval", "request"])
    assert (ns.view, ns.lane, ns.approval) == ("approve", "plugin:kilo", "request")

    code, out, err = ddflow(
        proj,
        capsys,
        "--agent",
        "impl-x",
        "lanes",
        "approve",
        "plugin:kilo",
        "--approval",
        "request",
    )
    assert code == 3 and "unrecognized arguments" not in err, (out, err)
    ask_id = asked(err)
    row = asks_of(project_state(proj))[ask_id]
    assert row["verb"] == LH.VERB_CONSENT
    assert PL.digest() in row["text"]
    assert PL.FILE_NAME in row["text"] and f"version={PL.VERSION}" in row["text"]
    assert "tool.execute.before" in row["text"]
    assert LH.consent_diff().splitlines()[-1].strip() in row["text"]
    assert not [
        e
        for e in EventLog(proj, "probe").read_all()
        if e.kind == "approval.granted" and e.subject == LH.consent_subject("kilo")
    ]


def test_b7e65affef3_mcp_proxy_grant_and_changed_digest_need_a_new_person_decision(proj):
    text, refused = mcp(proj, view="approve", lane="plugin:kilo", approval="request")
    assert refused
    ask_id = asked(text)
    preview = asks_of(project_state(proj))[ask_id]["text"]
    assert PL.digest() in preview and "tool.execute.before" in preview
    text, refused = mcp(proj, view="approve", lane="plugin:kilo", approval=ask_id)
    assert refused, text

    assert person_approves(proj, ask_id) == 0
    text, refused = mcp(proj, view="approve", lane="plugin:kilo", approval=ask_id)
    assert not refused, text
    events = EventLog(proj, "probe").read_all()
    grant_row = [e for e in events if e.kind == "approval.granted"][-1]
    assert grant_row.subject == LH.consent_subject("kilo")
    assert grant_row.data["digest"] == PL.digest()
    assert grant_row.data["proxy"]["ask"] == ask_id
    assert approval.check(project_state(proj), LH.consent_subject("kilo"), PL.digest()).ok
    _text, refused = mcp(proj, view="approve", lane="plugin:kilo", approval=ask_id)
    assert refused  # the person-request approval is single use


def test_b7e65affef3_person_terminal_needs_no_id_and_agent_cannot_grant_directly():
    rec = Rec()
    denied = _person_approve(rec, "plugin:kilo")
    assert denied.ok, denied.reason
    assert approval.check(rec.state(), LH.consent_subject("kilo"), PL.digest()).ok

    other = Rec()
    with pytest.raises(approval.ApprovalRefused):
        LH.grant(other, "kilo", requested_agent="impl-x")
    assert other.log.events == []


def test_b7e65affef3_revoke_repeat_and_changed_plugin_digest_follow_latest_consent(monkeypatch):
    for harness in ("kilo", "opencode"):
        rec = Rec()
        assert _person_approve(rec, f"plugin:{harness}").ok
        assert _person_approve(rec, f"plugin:{harness}").ok  # idempotent in effect
        assert LH.missing_consent(harness, rec.state()) is None

        revoked = _person_approve(rec, f"revoke-plugin:{harness}")
        assert revoked.ok and revoked.data["digest"] == LH.REVOKED
        missing = LH.missing_consent(harness, rec.state())
        assert missing is not None and f"ddflow lanes approve plugin:{harness}" in missing.how

        assert _person_approve(rec, f"plugin:{harness}").ok
        assert LH.missing_consent(harness, rec.state()) is None
        original = PL.TEMPLATE
        monkeypatch.setattr(PL, "TEMPLATE", original + "\n// independently changed fixture\n")
        changed = LH.missing_consent(harness, rec.state())
        assert changed is not None and changed.digest == PL.digest() != content_digest(
            original, "sha256"
        )
        assert _person_approve(rec, f"plugin:{harness}").ok
        assert LH.missing_consent(harness, rec.state()) is None
        monkeypatch.setattr(PL, "TEMPLATE", original)


def test_b7e65affef3_later_other_digest_does_not_resurrect_revoked_plugin(monkeypatch):
    rec = Rec()
    assert _person_approve(rec, "plugin:kilo").ok
    assert _person_approve(rec, "revoke-plugin:kilo").ok
    monkeypatch.setattr(PL, "TEMPLATE", PL.TEMPLATE + "\n// a second consented source fixture\n")
    assert _person_approve(rec, "plugin:kilo").ok
    assert LH.missing_consent("kilo", rec.state()) is None

    monkeypatch.undo()  # roll the source back to the revoked bytes, not the newer consented bytes
    missing = LH.missing_consent("kilo", rec.state())
    assert missing is not None
    assert missing.digest == content_digest(PL.TEMPLATE, "sha256")
    assert "ddflow lanes approve plugin:kilo" in missing.how


def test_b7e65affef3_consent_is_generic_over_descriptor_harnesses(monkeypatch):
    descriptor = harnessreg.get("kilo")
    assert descriptor is not None
    real_get = harnessreg.get
    monkeypatch.setattr(
        harnessreg, "get", lambda name: descriptor if name == "fixture-harness" else real_get(name)
    )
    monkeypatch.setitem(LH.DOORS, "fixture-harness", ("plugin-home", "verified"))
    rec = Rec()
    assert _person_approve(rec, "plugin:fixture-harness").ok
    assert rec.state().approvals[LH.consent_subject("fixture-harness")][0]["digest"] == PL.digest()
    assert LH.missing_consent("fixture-harness", rec.state()) is None


def test_b7e65affef3_same_launch_passes_only_after_matching_person_consent(
    tmp_path, tree, monkeypatch
):
    t = tpl()
    rec = _template_log(t)
    monkeypatch.setenv("LAN_ENDPOINT_KEY", "fixture-value-not-a-real-credential")
    boundary = StartBoundary()
    monkeypatch.setattr(LN, "_start", boundary)
    before = LN.launch(request(tmp_path, tree, t=t, st=rec.state()))
    assert isinstance(before, LN.Refused) and boundary.calls == 0
    assert before.consent is not None and before.consent.digest == PL.digest()
    assert "ddflow lanes approve plugin:kilo" in before.reasons[0]

    assert _person_approve(rec, "plugin:kilo").ok
    after = LN.launch(request(tmp_path, tree, t=t, st=rec.state()))
    assert isinstance(after, LN.Launched), after
    assert boundary.calls == 1

    monkeypatch.setattr(PL, "TEMPLATE", PL.TEMPLATE + "\n// changed after the person looked\n")
    stale = LN.launch(request(tmp_path, tree, t=t, st=rec.state()))
    assert isinstance(stale, LN.Refused) and boundary.calls == 1
    assert PL.digest() in stale.reasons[0]


def _approved_spawn_project(repo, monkeypatch):
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "X-1", "--title", "work", "--globs", "src/x/*.py")[0] == 0
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "lane-templates.toml").write_text(
        '[template.kl]\nharness = "kilo"\nroute = "lan-vllm"\nfamily = "deepseek"\nbudget_usd = 1.0\n'
    )
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write("\n[spawn]\nenabled = true\n")
    templates, _ = T.load(local / "lane-templates.toml", repo)
    t = templates["kl"]
    EventLog(repo, "operator").append(
        "approval.granted",
        t.subject,
        {
            "subject": t.subject,
            "digest": t.digest(),
            "human": True,
            "user": "op",
            "host": "h",
            "token_hash": "",
            "note": "",
        },
    )
    example = paths.package_dir() / "models" / "routes" / "local.example.toml"
    (local / "models.toml").write_text(
        example.read_text().replace('s = "unverified"', 's = "verified"')
    )
    monkeypatch.setenv("LAN_ENDPOINT_KEY", "fixture-value-not-a-real-credential")
    monkeypatch.setattr(T, "problems", lambda t, root=None: [])
    return t


def test_b7e65affef3_plan_and_run_preflight_expose_missing_plugin_digest(repo, monkeypatch):
    _approved_spawn_project(repo, monkeypatch)
    planned = spawn_api.spawn(repo, plan=True, worker="kilo", master="claude", item="X-1")
    run = planned.data["plan"]["run"]
    assert run["available"] is False, run
    entry = next(row for row in run["unapproved"] if "plugin:kilo" in row["why"])
    assert PL.digest() in entry["why"] and "ddflow lanes approve plugin:kilo" in entry["why"]

    started = []
    monkeypatch.setattr(spawn_run, "_start", lambda *args: started.append(args) or O.ok("spawn"))
    refused = spawn_run.run(repo, template="kl", item="X-1")
    assert refused.exit == O.REFUSED and not started
    assert "ddflow lanes approve plugin:kilo" in refused.reason

    log = EventLog(repo, "operator")
    cfg = Config.load(repo)
    st = fold(log.read_all(), strict=False)
    assert lane_template_approve(repo, "plugin:kilo", cfg, log, st).ok
    planned = spawn_api.spawn(repo, plan=True, worker="kilo", master="claude", item="X-1")
    assert planned.data["plan"]["run"]["available"] is True


def test_b7e65affef3_failed_supervisor_start_has_no_live_owned_process(repo, monkeypatch):
    _approved_spawn_project(repo, monkeypatch)
    log = EventLog(repo, "operator")
    cfg = Config.load(repo)
    st = fold(log.read_all(), strict=False)
    assert lane_template_approve(repo, "plugin:kilo", cfg, log, st).ok
    monkeypatch.setattr(
        spawn_run,
        "job_detach",
        lambda *args, **kwargs: O.failed("spawn", "controlled start failure"),
    )
    called = []
    monkeypatch.setattr(spawn_run, "launch_brief", lambda *args: called.append(args) or "")
    got = spawn_run.run(repo, template="kl", item="X-1")
    assert got.exit == O.FAIL and called
    from ddflow.services.lanes import registry as REG

    entries = REG.all_entries(repo)
    assert len(entries) == 1 and entries[0].state == REG.FAILED
    assert entries[0].supervisor_pid == 0
    assert not REG.supervisor_alive(entries[0])


def test_b7e65affef3_plugin_route_prefixes_cannot_be_stolen_by_template_names():
    for name in ("plugin:kilo", "revoke-plugin:kilo"):
        assert any("reserved" in p for p in T.problems(tpl(name=name))), name


def test_b7e65affef3_new_verbs_join_the_existing_approval_catalog():
    for verb, command in (
        (LH.VERB_CONSENT, "ddflow lanes approve plugin:<harness> --approval request|ID"),
        (LH.VERB_REVOKE, "ddflow lanes approve revoke-plugin:<harness> --approval request|ID"),
    ):
        assert sites.BY_VERB[verb].command == command
        assert sites.BY_VERB[verb].tier == sites.T2
    assert LH.VERB_CONSENT != T.VERB
