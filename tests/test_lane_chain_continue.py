"""A released lane sees the next ready member of its recorded chain."""

from __future__ import annotations

from conftest import run_cli

from ddflow import api
from ddflow.api import mergequeue_add as merge_queue
from ddflow.api.lane_assignment import lane_assign
from ddflow.config import Config
from ddflow.core import continuation as decision
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.infra.procowner import Instance
from ddflow.services import continuation
from ddflow.services.lanes import launch_template
from ddflow.services.lanes import owner as lane_owner
from ddflow.services.lanes.chain_records import ChainLedger


def _run(repo, *args, agent="controller"):
    code, out, err = run_cli(repo, *args, agent=agent)
    assert code == 0, out + err


def _ready_chain(repo, *, template=True, owner=None, finish_first=True, depends_on_first=True):
    _run(repo, "init")
    with (repo / ".ddflow" / "config.toml").open("a", encoding="utf-8") as cfg:
        cfg.write(
            '\n[gates]\nrequire_outcome = false\nrequired = []\ntask_pipeline = ["ci", "merge"]\n'
        )
        cfg.write('\n[agent]\nfamily = "anthropic"\nreviewer_family_must_differ = false\n')
        cfg.write("\n[lanes]\nrelease_gates = []\nrelease_machine_gates = []\n")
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
    needs = ("--needs", "First") if depends_on_first else ()
    _run(repo, "task", "add", "Second", "--title", "Second link", "--globs", "second.py", *needs)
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
    assert "Second" not in merge_queue._release_text(cfg, log, "First", "delivery", released=True)

    _run(repo, "claim", "First", "--no-worktree", agent="delivery")
    _run(repo, "complete", "First", agent="delivery")
    text = merge_queue._release_text(cfg, log, "First", "delivery", released=True)
    assert "Second is next in chain" in text and "step 2 of 2" in text
    assert "ddflow next --lane delivery" in text


def _continuation_answer(repo, *, sid=None):
    cfg = Config.load(repo)
    cfg.continuation.mode = "ask"
    events = EventLog(repo).read_all()
    state = fold(events, strict=False)
    if sid is None:
        active = [s.id for s in state.sessions.values() if s.agent == "delivery" and not s.ended_at]
        assert len(active) <= 1, active
        sid = next(iter(active), "native-session")
    inputs, _ = continuation.gather(
        repo,
        cfg,
        state,
        agent="delivery",
        sid=sid,
        harness="",
        loop_guard_active=False,
        events=events,
    )

    return decision.decide(inputs)


def test_existing_continuation_prompt_uses_the_same_ready_successor(repo):
    _ready_chain(repo)

    answer = _continuation_answer(repo)
    assert answer.action == decision.NOTE
    assert "ddflow claim Second" in answer.prompt


def test_shared_identity_keeps_ready_chain_order_without_suggesting_held_work(repo):
    _ready_chain(repo)
    _run(repo, "task", "add", "Held", "--title", "Other session work", "--globs", "held.py")
    _run(repo, "claim", "Held", "--no-worktree", agent="delivery")
    log = EventLog(repo, "delivery")
    log.append("session.started", "observing-session", {})
    log.append("session.started", "holding-session", {})

    answer = _continuation_answer(repo, sid="observing-session")

    assert answer.action == decision.NOTE and "Held" not in answer.prompt
    assert "ddflow claim Second" in answer.prompt


def test_active_handover_agrees_with_pull_and_stop_before_merge(repo, monkeypatch):
    _ready_chain(repo, finish_first=False, depends_on_first=False)
    _run(repo, "claim", "First", agent="delivery")
    monkeypatch.setattr(
        merge_queue,
        "start_integrator",
        lambda *_a, **_kw: {"started": False, "reason": "hold the entry in the test queue"},
    )

    release = merge_queue.queue_add(repo, "First", agent="delivery", release=True)

    assert release.ok and release.data["lease_released"], release.reason
    assert "Second is next in chain" in release.data["text"]
    assignment = ChainLedger.from_events(EventLog(repo).read_all()).by_lane["delivery"]
    assert assignment.next_item == "First"
    assert api.next_lane(repo, lane="delivery", agent="delivery").data["item"] == "Second"
    assert "ddflow claim Second" in _continuation_answer(repo).prompt

    assert merge_queue.queue_remove(repo, "First", agent="delivery").ok
    assert api.next_lane(repo, lane="delivery", agent="delivery").data["item"] == "First"
    assert "ddflow claim First" in _continuation_answer(repo).prompt
