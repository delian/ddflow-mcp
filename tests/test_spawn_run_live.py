"""DX-spawn-identity-instance: every launch owns one fresh identity across every route.

No real worker or network runs here. Process plans are pure; supervised-launch tests use a fake
claim and detached job, plus the real exclusive lane registry.
"""

from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from conftest import run_cli
from test_spawn_plan import _inputs, _spec

from ddflow.api import spawn as API
from ddflow.config import Config
from ddflow.core import naming
from ddflow.core import outcome as O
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
    run_cli(repo, "init")
    args = {"plan": True, "worker": "hermes", "model": "m", "master": "claude", "task": "same"}
    one, two = (API.spawn(repo, **args) for _ in range(2))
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


def _race_candidates(monkeypatch):
    local = threading.local()

    def draw(_alphabet):
        count = getattr(local, "count", 0)
        local.count = count + 1
        return "b" if count < 4 else "c"

    monkeypatch.setattr(naming.secrets, "choice", draw)


def test_concurrent_identical_supervised_launches_reserve_unique_names_before_claiming(
    tmp_path, monkeypatch
):
    barrier = threading.Barrier(2, timeout=10)
    claims = []
    claims_lock = threading.Lock()

    def claim(_repo, _item, *, agent, **_kw):
        with claims_lock:
            claims.append(agent)
        barrier.wait()
        return O.ok("claim", holder=agent, worktree="/work/" + agent)

    SR, template, _cfg = _fake_launch(monkeypatch, tmp_path, claim)
    _race_candidates(monkeypatch)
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


def test_new_workers_from_current_holder_do_not_reuse_its_identity(tmp_path, monkeypatch):
    holder = "Legacy.Holder"
    log = NS(agent_id=holder, shards=lambda: [])
    st = NS(items={"X1": NS(lease=NS(holder=holder))})
    monkeypatch.setattr(API, "_load", lambda *a, **kw: (log, Config(), st))
    monkeypatch.setattr(
        API, "_item_and_brief", lambda *a: (P.ItemInfo("X1", str(tmp_path)), "brief", "")
    )
    args = {
        "plan": True,
        "worker": "kilo",
        "model": "m",
        "master": "claude",
        "item": "X1",
        "agent": holder,
    }

    first, second = (API.spawn(tmp_path, **args) for _ in range(2))
    resumed = API.spawn(tmp_path, **args, worktree="adopt")

    assert first.ok and second.ok and resumed.ok
    first_id, second_id = [out.data["plan"]["identity"]["agent"] for out in (first, second)]
    assert first_id != second_id and holder not in (first_id, second_id)
    assert resumed.data["plan"]["identity"]["agent"] == holder


def test_slow_claim_refreshes_starting_grace_before_supervisor_launch(tmp_path, monkeypatch):
    wall = [100.0]

    def claim(_repo, _item, *, agent, **_kw):
        wall[0] += REG.STARTING_GRACE_S + 1
        return O.ok("claim", holder=agent, worktree="/worker")

    SR, template, _cfg = _fake_launch(monkeypatch, tmp_path, claim)
    monkeypatch.setattr(SR, "CLOCK", NS(wall=lambda: wall[0]))

    def start(_repo, _item, _command, **_kw):
        (lane,) = REG.all_entries(tmp_path)
        assert REG.live(lane, wall[0])
        return O.ok("job", pid=123)

    monkeypatch.setattr(SR, "job_detach", start)
    assert SR._start(tmp_path, template, "X1", "lead", 0).ok


def test_api_collision_keeps_the_normal_plan_shape(tmp_path, monkeypatch):
    cfg = Config()
    cfg.naming.template = "{role}-{rand}"
    cfg.naming.max_tries = 1
    log = NS(agent_id="lead", shards=lambda: [])
    st = NS(items={})
    REG.write(REG.Entry(lane="WORKER-BBBB", repo=str(tmp_path)))
    monkeypatch.setattr(API, "_load", lambda *a, **kw: (log, cfg, st))
    monkeypatch.setattr(naming.secrets, "choice", lambda _alphabet: "b")

    out = API.spawn(tmp_path, worker="hermes", model="m", master="claude")

    assert out.exit == O.REFUSED
    plan = out.data["plan"]
    assert plan["schema"] == P.SCHEMA
    assert plan.keys() == P.Plan(worker="hermes", master="claude").to_dict().keys()
    assert plan["refused"][0]["code"] == "identity_collision"
    assert out.data["engine"]["action"] == "refuse"


def test_unreadable_case_twin_registry_file_still_reserves_the_name(tmp_path):
    from ddflow.api import spawn_run

    REG.directory(tmp_path).mkdir(parents=True)
    REG.path(tmp_path, "Legacy-Case").write_text("interrupted write")
    log = NS(shards=lambda: [])
    st = NS(items={})

    assert "Legacy-Case" in spawn_run.taken_names(tmp_path, log, st)


def test_failed_release_after_registration_error_keeps_the_recovery_route(tmp_path, monkeypatch):
    SR, template, _cfg = _fake_launch(
        monkeypatch, tmp_path, lambda *a, agent, **kw: O.ok("claim", holder=agent)
    )
    write = REG.write

    def fail_finalize(entry, *, exclusive=False):
        if not exclusive:
            raise OSError("registry finalization failed")
        write(entry, exclusive=True)

    monkeypatch.setattr(REG, "write", fail_finalize)
    monkeypatch.setattr(SR, "release", lambda *a, **kw: O.failed("release", "lease store busy"))

    out = SR._start(tmp_path, template, "X1", "lead", 0)

    assert out.exit == O.FAIL
    assert "lease store busy" in out.reason
    assert "ddflow recover --item X1 --plan" in out.reason
    assert len(REG.all_entries(tmp_path)) == 1


@pytest.mark.parametrize("launch_supervisor", [False, True])
def test_concurrent_spawns_do_not_share_identity(tmp_path, monkeypatch, launch_supervisor):
    SR, template, cfg = _fake_launch(
        monkeypatch, tmp_path, lambda *a, agent, **kw: O.ok("claim", holder=agent)
    )
    log = NS(agent_id="lead", shards=lambda: [])
    st = NS(items={})
    monkeypatch.setattr(API, "_load", lambda *a: (log, cfg, st))
    monkeypatch.setattr(API, "_item_and_brief", lambda *a: (P.ItemInfo("kl", ""), "brief", ""))
    barrier = threading.Barrier(2, timeout=10)
    taken_names = SR.taken_names

    def same_snapshot(*a):
        snapshot = taken_names(*a)
        barrier.wait()
        return snapshot

    monkeypatch.setattr(SR, "taken_names", same_snapshot)
    _race_candidates(monkeypatch)

    def plan():
        return API.spawn(tmp_path, plan=True, worker="kilo", model="m", master="claude", item="kl")

    def start():
        return SR._start(tmp_path, template, "kl", "lead", 0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(plan)
        second = pool.submit(start if launch_supervisor else plan)
        planned, other = first.result(timeout=15), second.result(timeout=15)

    assert planned.ok and other.ok
    plan_id = planned.data["plan"]["identity"]["agent"]
    other_id = (
        other.data["lane"]["holder"]
        if launch_supervisor
        else other.data["plan"]["identity"]["agent"]
    )
    assert {plan_id, other_id} == {"kl-bbbb", "kl-cccc"}
    assert [e.lane for e in REG.all_entries(tmp_path)] == ([other_id] if launch_supervisor else [])
    assert not REG.stop_requested(tmp_path, plan_id)


def test_stale_plan_reservations_age_out_without_counting_as_workers(tmp_path):
    REG.reserve_name(tmp_path, "old-plan", now=100, max_age_s=100, timeout_s=1)
    marker = REG.directory(tmp_path) / "plans" / "old-plan"
    os.utime(marker, (100, 100))
    assert REG.all_entries(tmp_path) == []
    with pytest.raises(FileExistsError):
        REG.reserve_name(tmp_path, "old-plan", now=200, max_age_s=100, timeout_s=1)

    entry = REG.Entry(lane="old-plan", repo=str(tmp_path), started_at=201)
    REG.reserve_name(tmp_path, "old-plan", now=201, max_age_s=100, timeout_s=1, entry=entry)

    assert not marker.exists()
    assert REG.read(tmp_path, "old-plan") == entry


def test_unreadable_identity_storage_fails_without_emitting_a_plan(tmp_path, monkeypatch):
    cfg = Config()
    log = NS(agent_id="lead", shards=lambda: [])
    st = NS(items={})
    monkeypatch.setattr(API, "_load", lambda *a: (log, cfg, st))
    path = REG.directory(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("not a directory")

    out = API.spawn(tmp_path, plan=True, worker="hermes", model="m", master="claude")

    assert out.exit == O.FAIL
    assert out.data["plan"] == {}
    assert "lane registry could not be read" in out.reason


def test_one_call_reports_the_identity_of_the_lane_it_started(tmp_path, monkeypatch):
    from ddflow.api import spawn_run

    name = "lane-kilo-bbbb"
    monkeypatch.setattr(
        spawn_run, "run", lambda *a, **kw: O.ok("spawn", lane={"id": name, "holder": name})
    )
    preview = P.Plan(worker="kilo", master="claude", ready=True, route="run").to_dict()
    preview["identity"] = {"agent": "preview-kilo-cccc"}
    preview["brief"] = "This lease belongs to preview-kilo-cccc."
    preview["run"]["call"] = {"mcp": {"arguments": {"template": "kl", "item": "X1"}}}

    out = API._engine(tmp_path, preview, "", _inputs("kilo"), False, None, 0, "lead")

    assert out.ok
    identity = out.data["plan"]["identity"]
    assert identity == {
        "agent": name,
        "env": {"DDFLOW_AGENT": name},
        "flag": f"--agent {name}",
        "mcp": {"as_agent": name},
    }
    assert preview["identity"]["agent"] == "preview-kilo-cccc"
    assert not out.data["plan"]["brief"]
    assert "preview-kilo-cccc" in preview["brief"]


def test_impossible_naming_policy_uses_configuration_refusal_on_all_routes(tmp_path, monkeypatch):
    SR, template, cfg = _fake_launch(monkeypatch, tmp_path, lambda *a, **kw: O.ok("claim"))
    cfg.naming.template = "excessively-long-prefix-{role}-{rand}"
    cfg.naming.max_length = 16
    log = NS(agent_id="lead", shards=lambda: [])
    st = NS(items={})
    monkeypatch.setattr(API, "_load", lambda *a: (log, cfg, st))
    api = API.spawn(tmp_path, plan=True, worker="hermes", model="m", master="claude")
    pure = P.plan(_spec("kilo"), _inputs("kilo", naming=cfg.naming))
    supervised = SR._start(tmp_path, template, "X1", "lead", 0)

    assert api.exit == supervised.exit == O.REFUSED
    for row in (api.data["refused"][0], pure.refused[0], supervised.data["refused"][0]):
        assert row["code"] == "identity_configuration"
        assert "max_length" in row["reason"]
        assert row["next"] == "ddflow config --explain --filter naming"


def test_wrong_reservation_directory_type_is_a_storage_failure(tmp_path, monkeypatch):
    cfg = Config()
    log = NS(agent_id="lead", shards=lambda: [])
    st = NS(items={})
    monkeypatch.setattr(API, "_load", lambda *a: (log, cfg, st))
    plans = REG.directory(tmp_path) / "plans"
    plans.parent.mkdir(parents=True)
    plans.write_text("not a directory")
    attempts = []

    def draw(_alphabet):
        attempts.append("b")
        return "b"

    monkeypatch.setattr(naming.secrets, "choice", draw)
    out = API.spawn(tmp_path, plan=True, worker="hermes", model="m", master="claude")

    assert out.exit == O.FAIL
    assert "could not be reserved" in out.reason
    assert len(attempts) == cfg.naming.rand_length


def test_reservation_checks_plan_case_twins_in_its_critical_section(tmp_path):
    REG.reserve_name(tmp_path, "Worker-X", now=1, max_age_s=100, timeout_s=1)
    with pytest.raises(FileExistsError):
        REG.reserve_name(tmp_path, "worker-x", now=1, max_age_s=100, timeout_s=1)


def test_adoption_with_a_cli_only_name_keeps_the_existing_owner(tmp_path, monkeypatch):
    holder = "Legacy / person"
    log = NS(agent_id=holder, shards=lambda: [])
    st = NS(
        items={"X1": NS(lease=NS(holder=holder), removed=False, worktree=str(tmp_path), tags=[])}
    )
    monkeypatch.setattr(API, "_load", lambda *a: (log, Config(), st))
    monkeypatch.setattr(API, "agent_brief", lambda *a, **kw: O.ok("brief", brief="worker brief"))

    out = API.spawn(
        tmp_path,
        plan=True,
        worker="kilo",
        model="m",
        master="claude",
        item="X1",
        worktree="adopt",
        agent=holder,
    )

    assert out.exit == O.REFUSED
    (row,) = out.data["refused"]
    assert row["code"] == "resume_requires_cli"
    assert holder in row["reason"]
    assert row["next"] == "ddflow --agent 'Legacy / person' brief X1"
    assert out.data["plan"]["claim"] is None and out.data["plan"]["identity"] == {}
