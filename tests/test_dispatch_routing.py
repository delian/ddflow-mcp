"""Bounded routing identity, operator-text and admission regressions."""

from __future__ import annotations

from types import SimpleNamespace


def test_mixed_launch_and_pause_never_calls_backend(repo, monkeypatch):
    from ddflow.api import dispatch_launch

    def unexpected(*args, **kwargs):
        raise AssertionError("mixed drain and launch reached the lane backend")

    monkeypatch.setattr(dispatch_launch, "launch", unexpected)
    outcome = dispatch_launch.route(repo, launch_it=True, pause=True)

    assert outcome.exit == 3
    assert outcome.kind == "dispatch"
    assert "cannot also set --pause or --resume" in outcome.reason
    assert not (repo / ".ddflow" / "events" / "controller.jsonl").exists()

    from conftest import run_cli

    code, out, error = run_cli(repo, "dispatch", "--launch", "--resume")
    assert (code, out) == (3, "")
    assert "cannot also set --pause or --resume" in error

    from ddflow.surfaces.mcp import Server

    response = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_view",
                "arguments": {"action": "dispatch", "launch": True, "resume": True},
            },
        }
    )
    assert "cannot also set --pause or --resume" in response["result"]["content"][0]["text"]


def test_late_pause_or_hard_stop_skips_remaining_backend_starts(repo, monkeypatch):
    from ddflow.api import dispatch_launch
    from ddflow.core import outcome as O

    for kind in ("paused", "hard_stop"):
        monkeypatch.setattr(dispatch_launch, "_config_refusal", lambda _repo: "")
        monkeypatch.setattr(dispatch_launch, "_fresh_template_refusal", lambda *_: "")
        paused = {"value": False}
        monkeypatch.setattr(dispatch_launch._dispatch, "_pause_state", lambda _log: paused["value"])
        calls = []

        def backend(_name, _verb, _repo, **kwargs):
            calls.append(kwargs["item"])
            if kind == "paused":
                paused["value"] = True
            else:
                stop = repo / ".ddflow/local/dispatch.stop"
                stop.parent.mkdir(parents=True, exist_ok=True)
                stop.write_text("operator stopped\n")
            return O.ok("backend", lane="lane-one")

        monkeypatch.setattr(dispatch_launch.BE, "call", backend)
        rows = [{"item": "FIRST", "agent": "worker"}, {"item": "LATER", "agent": "worker"}]
        started, skipped = dispatch_launch._run_rows(
            repo, "local", rows, "controller", repo / ".ddflow/local/dispatch.kill"
        )

        assert calls == ["FIRST"]
        assert started == [
            {"item": "FIRST", "template": "worker", "backend": "local", "lane": "lane-one"}
        ]
        assert skipped[0]["item"] == "LATER"
        expected = "hard-stop" if kind == "hard_stop" else "paused"
        assert expected in skipped[0]["why"]
        monkeypatch.undo()


def test_no_parsed_cache_pauses_resumes_and_audits_once(repo):
    from conftest import run_cli

    from ddflow.api.dispatch import dispatch
    from ddflow.infra.log import EventLog

    code, out, error = run_cli(repo, "config", "log.reuse_parsed", "false")
    assert code == 0, out + error
    assert dispatch(repo, pause=True, agent="controller", briefs=False).exit == 0
    assert dispatch(repo, pause=False, agent="controller", briefs=False).exit == 0
    result = dispatch(repo, mode="tick", agent="controller", briefs=False)
    assert result.exit == 0
    events = EventLog(repo).read_all()
    pauses = [event.data["paused"] for event in events if event.kind == "dispatch.paused"]
    audits = [event for event in events if event.kind == "dispatch.acted"]
    assert pauses == [True, False]
    assert len(audits) == 1
    assert audits[0].data["fingerprint"] == result.data["fingerprint"]


def test_operator_routes_are_unique_shell_quoted_and_admission_safe(cfg):
    import shlex

    from ddflow.api.dispatch_admission import _at_conflict
    from ddflow.api.dispatch_reservation import _configured_wait
    from ddflow.core.model import Item, State
    from ddflow.services.dispatch.actions import _adopt_resume, _launch_budget_row, _zero_cap

    tokens = ["ddflow", "claim", "item 'é-\N{ROCKET}", "--repo", "/tmp/a root"]
    configured = SimpleNamespace(act={"wait": "auto"}, actions_max=0, next_check_s=60)
    action = {
        "verb": "refill",
        "lane": "lane",
        "item": "ITEM",
        "state": "actionable",
        "next_call": {"cli": tokens},
    }
    exact = shlex.join(tokens)
    assert _launch_budget_row(action, 0)["question"].endswith(exact)
    assert _zero_cap(action)["question"].endswith(f"{exact}. dispatch.actions_max is zero.")
    assert _configured_wait(
        configured, "controller", action, kind="launch_budget", why="wait", instruction="Start"
    )["question"].endswith(exact)
    already_rendered = "ddflow claim ITEM --repo '/tmp/a root'"
    assert _configured_wait(
        configured,
        "controller",
        {**action, "next_call": {"cli": already_rendered}},
        kind="launch_budget",
        why="wait",
        instruction="Start",
    )["question"].endswith(already_rendered)

    ordinary = {"id": "resume:lane:ITEM", "verb": "resume"}
    adoption = _adopt_resume(cfg, "lane", "ITEM", "controller", None, "renew", epoch=7)
    later = _adopt_resume(cfg, "lane", "ITEM", "controller", None, "renew", epoch=8)
    assert len({ordinary["id"], adoption["id"], later["id"]}) == 3
    assert (
        adoption["id"]
        == _adopt_resume(cfg, "lane", "ITEM", "controller", None, "renew", epoch=7)["id"]
    )

    item = Item("REAL", "task", globs=["src/scope.py"])
    assert (
        _at_conflict(State(items={item.id: item}), cfg, item, "controller", {}, [None], "fill")
        is False
    )


def test_launch_allowance_charges_old_acquisition_once_inside_window(cfg):
    from datetime import UTC, datetime

    from ddflow.core.events import Event
    from ddflow.services.orchestrator import remaining_launches

    old = 1_000.0
    cfg.dispatch.launches_per_h = 1
    events = [
        Event(
            kind="lease.acquired",
            subject="WORK",
            agent="lane",
            ts=datetime.fromtimestamp(old, UTC).isoformat(),
            data={"item": "WORK", "instance": "lane", "claim": "old"},
        )
    ]

    # Each call derives allowance afresh from events and its independently supplied clock.
    # An out-of-window claim costs none and cannot leave suppression state across polls.
    assert remaining_launches(events, cfg, old + 3601) == 1
    assert remaining_launches(events, cfg, old + 1800) == 0
    assert remaining_launches(events, cfg, old + 3601) == 1


def test_adoptable_yield_stays_advisory_without_park_execution(cfg):
    from ddflow.api.dispatch_projection import _allowed_resume_moves
    from ddflow.services.dispatch.actions import Rest, contract
    from ddflow.services.dispatch.plan import Move

    move = Move("YIELD", "adoptable-lane", "over the parallel limit")
    nudge = Move("NUDGE", "waiting-lane", "stalled work")
    owners = {move.lane: "adoptable:unowned", nudge.lane: "adoptable:unowned"}
    out = contract(
        cfg,
        [],
        rest=Rest(
            moves=[move, nudge],
            lanes={move.lane: {"item": "SHARED"}, nudge.lane: {"item": "WAITING"}},
            owners=owners,
        ),
        controller="controller",
    )

    assert not [action for action in out["actions"] if action["verb"] == "park"]
    assert out["peers"] == []
    assert _allowed_resume_moves([vars(move), vars(nudge)], out["actions"]) == [
        vars(move),
        vars(nudge),
    ]
    assert (
        _allowed_resume_moves(
            [vars(move), vars(nudge)],
            [{"verb": "wait", "mode": "off"}, {"verb": "park", "mode": "off"}],
        )
        == []
    )
