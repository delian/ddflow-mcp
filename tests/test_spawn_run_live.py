"""DX-spawn-identity-instance: every launch owns one fresh identity across every route.

No real worker or network runs here. Process plans are pure; supervised-launch tests use a fake
claim and detached job, plus the real exclusive lane registry.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS

from conftest import run_cli
from test_spawn_plan import _inputs, _spec

from ddflow.config import Config
from ddflow.core import naming
from ddflow.services.lanes import registry as REG
from ddflow.services.spawn import plan as P


def _process_plan(**over):
    item = P.ItemInfo("X1", "", planned="/work/proj/.ddflow/worktrees/X1")
    return P.plan(_spec("kilo", item="X1"), _inputs("kilo", item=item, **over))


def test_identical_process_plans_have_distinct_identities_but_one_identity_per_launch():
    first, second = _process_plan(), _process_plan()
    a, b = first.identity["agent"], second.identity["agent"]

    assert a != b
    assert first.agent_action["env"]["DDFLOW_AGENT"] == a
    assert first.identity["env"] == {"DDFLOW_AGENT": a}
    assert first.identity["mcp"] == {"as_agent": a}
    assert first.claim["mcp"]["arguments"]["as_agent"] == a
    assert first.claim["argv"] == ["ddflow", "claim", "X1", "--agent", a]
    assert first.agent_action["on_launch_failure"]["mcp"]["arguments"]["as_agent"] == a


def test_offline_plans_use_the_shared_name_policy_without_a_coordinator():
    cfg = Config()
    cfg.naming.host_label = "offline-host"
    first = _process_plan(naming=cfg.naming, hostname="offline.example")
    second = _process_plan(naming=cfg.naming, hostname="offline.example")

    assert first.identity["agent"].startswith("x1-kilo-offline-host-")
    assert second.identity["agent"].startswith("x1-kilo-offline-host-")
    assert first.identity["agent"] != second.identity["agent"]


def test_same_agent_resume_keeps_its_recorded_legacy_name_case_and_spelling():
    held = "Recorded_Worker.Name"
    plan = _process_plan(current_name=held, taken_names=(held, "OTHER"))

    assert plan.identity["agent"] == held
    assert plan.identity["env"]["DDFLOW_AGENT"] == held
    assert plan.claim["mcp"]["arguments"]["as_agent"] == held


def test_two_identical_api_plans_never_share_a_brief_file(repo):
    from ddflow.api import spawn as api

    run_cli(repo, "init")
    args = {"plan": True, "worker": "hermes", "model": "m", "master": "claude", "task": "same"}
    one, two = (api.spawn(repo, **args) for _ in range(2))
    pa = one.data["plan"]
    pb = two.data["plan"]
    name = pa["identity"]["agent"]
    files = pa["agent_action"]["files"]

    assert pa["identity"]["agent"] != pb["identity"]["agent"]
    assert Path(files[0]["path"]).name.startswith(name + "-")
    assert pa["agent_action"]["files"][0]["path"] != pb["agent_action"]["files"][0]["path"]
    assert json.dumps(pa["identity"]) == json.dumps(
        {
            "agent": name,
            "env": {"DDFLOW_AGENT": name},
            "flag": f"--agent {name}",
            "mcp": {"as_agent": name},
        }
    )


def test_taken_names_span_shards_leases_and_the_lane_registry(tmp_path):
    from ddflow.api import spawn_run as SR

    REG.write(REG.Entry(lane="RegistryLane", holder="RegistryHolder", repo=str(tmp_path)))
    log = NS(shards=lambda: [Path("ShardCase.jsonl")])
    st = NS(items={"X": NS(lease=NS(holder="LeaseCase"))})

    taken = set(SR.taken_names(tmp_path, log, st))

    assert {"ShardCase", "LeaseCase", "RegistryLane", "RegistryHolder"} <= taken


def test_a_case_twin_from_the_registry_is_redrawn_across_routes(tmp_path, monkeypatch):
    from ddflow.api import spawn_run as SR

    cfg = Config()
    cfg.naming.template = "{role}-{rand}"
    REG.write(REG.Entry(lane="X1-BBBB", repo=str(tmp_path)))
    log = NS(shards=lambda: [])
    st = NS(items={})
    taken = SR.taken_names(tmp_path, log, st)
    chars = iter("bbbbcccc")

    assert naming.render(cfg.naming, role="X1", family="", host="", rand="bbbb") == "x1-bbbb"
    # The policy sees the registry spelling case-folded, so this launch moves to cccc.
    monkeypatch.setattr(naming.secrets, "choice", lambda _alphabet: next(chars))
    got = P.agent_name(_spec("kilo", item="X1"), config=cfg.naming, taken=taken)
    assert got == "x1-cccc"


def test_process_collision_bound_refuses_before_claiming(monkeypatch):
    cfg = Config()
    cfg.naming.template = "{role}-{rand}"
    cfg.naming.max_tries = 2
    chars = iter("bbbbcccc")
    monkeypatch.setattr(naming.secrets, "choice", lambda _alphabet: next(chars))

    plan = _process_plan(naming=cfg.naming, taken_names=("X1-BBBB", "x1-cccc"), hostname="offline")

    assert not plan.ready and plan.claim is None and plan.agent_action is None
    assert [r["code"] for r in plan.refused] == ["identity_collision"]
    assert "2 tries" in plan.refused[0]["reason"]


def test_core_reservation_retries_a_race_case_folds_and_preserves_resume():
    cfg = Config()
    cfg.naming.template = "{role}-{rand}"
    chars = iter("bbbbcccc")
    reserved = []

    def reserve(name):
        reserved.append(name)
        if name == "x1-bbbb":
            raise FileExistsError(name)

    got = naming.generate(
        cfg.naming,
        role="X1",
        host="",
        draw=lambda _alphabet: next(chars),
        reserve=reserve,
    )
    assert got.name == "x1-cccc" and reserved == ["x1-bbbb", "x1-cccc"]
    held = naming.generate(cfg.naming, role="ignored", current="Legacy_Name", taken=["LEGACY_NAME"])
    assert held == naming.Resolved("Legacy_Name", naming.RESUMED, held.note)
    assert held.note and "case" in held.note


def _fake_launch(monkeypatch, tmp_path, claim_impl):
    from ddflow.api import spawn_run as SR
    from ddflow.core import outcome as O

    cfg = Config()
    cfg.naming.template = "{role}-{rand}"
    cfg.naming.max_tries = 3
    log = NS(shards=lambda: [])
    st = NS(items={})
    monkeypatch.setattr(SR, "_load", lambda *a, **k: (log, cfg, st))
    monkeypatch.setattr(SR, "_hear_the_end", lambda *a, **k: None)
    monkeypatch.setattr(SR, "launch_brief", lambda *a, **k: "")
    monkeypatch.setattr(
        SR,
        "job_detach",
        lambda *a, **k: O.ok("job", pid=100 + len(REG.all_entries(tmp_path)), id="job"),
    )
    monkeypatch.setattr(SR, "claim", claim_impl)
    template = NS(
        name="kl", harness="kilo", family="", digest=lambda: "d", budget_usd=1.0, route="r"
    )
    return SR, template, cfg


def test_concurrent_identical_supervised_launches_reserve_unique_names_before_claiming(
    tmp_path, monkeypatch
):
    from ddflow.core import outcome as O

    barrier = threading.Barrier(2, timeout=10)
    claims = []
    claims_lock = threading.Lock()

    def claim(_repo, _item, *, agent, **_kw):
        with claims_lock:
            claims.append(agent)
        barrier.wait()
        return O.ok("claim", holder=agent, worktree="/work/" + agent)

    SR, template, _cfg = _fake_launch(monkeypatch, tmp_path, claim)
    local = threading.local()

    def draw(_alphabet):
        # Both launchers first choose bbbb. The exclusive registry lets one win; only its
        # competitor retries, with a deterministic different suffix.
        count = getattr(local, "count", 0)
        local.count = count + 1
        return "b" if count < 4 else "c"

    monkeypatch.setattr(naming.secrets, "choice", draw)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(SR._start, tmp_path, template, f"X-{i}", "lead", 0) for i in range(2)
        ]
        outcomes = [f.result(timeout=15) for f in futures]

    assert [out.exit for out in outcomes] == [O.OK, O.OK]
    lanes = [out.data["lane"]["id"] for out in outcomes]
    assert len(set(lanes)) == 2 and set(claims) == set(lanes)
    entries = REG.all_entries(tmp_path)
    assert {e.lane for e in entries} == set(lanes)
    assert all(e.holder == e.lane for e in entries)
    assert all(out.data["lane"]["holder"] == out.data["lane"]["id"] for out in outcomes)

    REG.request_stop(tmp_path, lanes[0])
    assert REG.stop_requested(tmp_path, lanes[0])
    assert not REG.stop_requested(tmp_path, lanes[1])
    assert REG.stop_path(tmp_path, lanes[0]) != REG.stop_path(tmp_path, lanes[1])


def test_atomic_registry_collisions_stop_at_the_shared_bound_before_any_claim(
    tmp_path, monkeypatch
):
    from ddflow.core import outcome as O

    claims = []
    attempts = []

    def claim(*_a, **kw):
        claims.append(kw.get("agent"))
        return O.ok("claim", holder=kw.get("agent"), worktree="/w")

    SR, template, cfg = _fake_launch(monkeypatch, tmp_path, claim)
    chars = iter("bbbbccccdddd")
    monkeypatch.setattr(naming.secrets, "choice", lambda _alphabet: next(chars))

    def collide(_entry, *, exclusive=False):
        attempts.append(exclusive)
        raise FileExistsError("already allocated by another launcher")

    monkeypatch.setattr(REG, "write", collide)
    out = SR._start(tmp_path, template, "X-1", "lead", 0)

    assert out.exit == O.REFUSED
    assert f"{cfg.naming.max_tries} tries" in out.reason
    assert len(attempts) == cfg.naming.max_tries and all(attempts)
    assert claims == []


def test_a_refused_claim_removes_only_its_own_fresh_registry_reservation(tmp_path, monkeypatch):
    from ddflow.core import outcome as O

    SR, template, _cfg = _fake_launch(
        monkeypatch,
        tmp_path,
        lambda *a, **k: O.refused("claim", "held by another worker"),
    )
    old = REG.Entry(lane="keep-me", repo=str(tmp_path))
    REG.write(old)

    out = SR._start(tmp_path, template, "X-1", "lead", 0)

    assert out.exit == O.REFUSED
    assert [e.lane for e in REG.all_entries(tmp_path)] == ["keep-me"]
