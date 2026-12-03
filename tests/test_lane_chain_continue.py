"""A released lane sees the next ready member of its recorded chain."""

from __future__ import annotations

from conftest import run_cli

from ddflow import api
from ddflow.api.lane_assignment import lane_assign
from ddflow.api.mergequeue_add import _release_text
from ddflow.config import Config
from ddflow.core import continuation as decision
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.infra.procowner import Instance
from ddflow.services import continuation
from ddflow.services.lanes import launch_template
from ddflow.services.lanes import owner as lane_owner


def _run(repo, *args, agent="controller"):
    code, out, err = run_cli(repo, *args, agent=agent)
    assert code == 0, out + err


def _ready_chain(repo, *, template=True, owner=None, finish_first=True):
    _run(repo, "init")
    with (repo / ".ddflow" / "config.toml").open("a", encoding="utf-8") as cfg:
        cfg.write("\n[gates]\nrequire_outcome = false\nrequired = []\n")
        cfg.write("\n[agent]\nreviewer_family_must_differ = false\n")
    if template:
        templates_path = repo / ".ddflow" / "local" / "lane-templates.toml"
        templates_path.parent.mkdir(parents=True, exist_ok=True)
        templates_path.write_text(
            '[template.delivery]\nharness = "kilo"\nroute = "deepseek"\n'
            'family = "deepseek"\ntrust = 1\nbudget_usd = 1.0\n',
            encoding="utf-8",
        )
        templates, notes = launch_template.load(templates_path)
        assert not notes, notes
        launch_template.approve(EventLog(repo, "operator"), templates["delivery"])
    _run(repo, "task", "add", "Alternative", "--title", "Other work", "--globs", "other.py")
    _run(repo, "task", "add", "First", "--title", "First link", "--globs", "first.py")
    _run(
        repo,
        "task",
        "add",
        "Second",
        "--title",
        "Second link",
        "--globs",
        "second.py",
        "--needs",
        "First",
    )
    if owner is not None:
        lane_owner.record_claim(EventLog(repo, "controller"), Config.load(repo), "delivery", owner)
        assignment = lane_assign(repo, "delivery", "First,Second", agent="controller")
        assert assignment.ok, assignment.reason
    else:
        _run(repo, "lanes", "assign", "delivery", "--items", "First,Second")
    if finish_first:
        _run(repo, "claim", "First", "--no-worktree", agent="delivery")
        _run(repo, "complete", "First", agent="delivery")


def test_next_lane_prefers_its_ready_chain_successor(repo):
    _ready_chain(repo)

    out = api.next_lane(repo, lane="delivery", agent="delivery")

    assert out.ok, out.reason
    assert out.data["item"] == "Second"
    assert any("step 2 of 2" in reason for reason in out.data["why"])

    _run(repo, "config", "lanes.chain_sticky", "false")
    assert api.next_lane(repo, lane="delivery", agent="delivery").data["item"] == "Alternative"

    _run(repo, "config", "lanes.chain_sticky", "true")
    _run(repo, "claim", "Second", "--no-worktree", agent="delivery")
    _run(repo, "complete", "Second", agent="delivery")
    after = api.next_lane(repo, lane="delivery", agent="delivery")
    assert after.data["item"] == "Alternative"
    assert any("ended: exhausted" in reason for reason in after.data["why"])


def test_native_lane_sees_its_verified_chain_hint_without_a_scored_offer(repo, monkeypatch):
    owner = Instance("controller-session", "boot", "pidns", "host", 123, "start")
    monkeypatch.setattr(lane_owner, "current_instance", lambda _cfg: owner)
    _ready_chain(repo, template=False, owner=owner)

    native = api.next_lane(repo, lane="delivery", agent="delivery")
    assert native.exit == 2 and native.data["item"] == ""
    assert "Second is next in chain" in native.reason and "no template" in native.reason

    unrelated = api.next_lane(repo, lane="delivery", agent="another-lane")
    assert unrelated.exit == 2 and "Second" not in unrelated.reason


def test_release_does_not_offer_a_successor_until_its_dependency_is_done(repo):
    _ready_chain(repo, finish_first=False)
    log = EventLog(repo, "delivery")
    cfg = Config.load(repo)
    assert "Second" not in _release_text(cfg, log, "First", "delivery", released=True)

    _run(repo, "claim", "First", "--no-worktree", agent="delivery")
    _run(repo, "complete", "First", agent="delivery")
    text = _release_text(cfg, log, "First", "delivery", released=True)
    assert "Second is next in chain" in text and "step 2 of 2" in text
    assert "ddflow next --lane delivery" in text


def test_existing_continuation_prompt_uses_the_same_ready_successor(repo):
    _ready_chain(repo)
    cfg = Config.load(repo)
    cfg.continuation.mode = "ask"
    events = EventLog(repo).read_all()
    state = fold(events, strict=False)
    active = [s.id for s in state.sessions.values() if s.agent == "delivery" and not s.ended_at]
    assert len(active) <= 1, active
    inputs, _ = continuation.gather(
        repo,
        cfg,
        state,
        agent="delivery",
        sid=next(iter(active), "native-session"),
        harness="",
        loop_guard_active=False,
        events=events,
    )

    answer = decision.decide(inputs)
    assert answer.action == decision.NOTE
    assert "ddflow claim Second" in answer.prompt
