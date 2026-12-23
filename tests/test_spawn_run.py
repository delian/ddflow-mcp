"""XA-spawn-run: `ddflow spawn --run` starts a worker detached from the caller and returns at once.

The falsifier (`test_the_lane_outlives_the_parent_and_status_reads_its_events`) failed before the
verb existed: there was no `spawn --run`, and the tick path held the lane's stream in a process that
died with its caller. Only the FAKE agent (tests/fixtures/lane_driver/fake_agent.py) ever runs: no
real agent, no model, no network. The harness is `claude`, described by a PROJECT descriptor override
(`.ddflow/harnesses.d/claude.toml`), as in tests/test_lane_launch_generic.py.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
import threading
import time
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli
from _wait import scaled, wait_until
from test_lane_launch_generic import CLAUDE, RECORDING, STREAM_RULES

from ddflow.api import spawn_run as SR
from ddflow.config import Config
from ddflow.infra import paths
from ddflow.infra.log import EventLog
from ddflow.services import harnessreg as HR
from ddflow.services import jobs as J
from ddflow.services import modelreg
from ddflow.services.lanes import capacity as CAP
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import launch_template as T
from ddflow.services.lanes import registry as REG

FAKE_AGENT = Path(__file__).resolve().parent / "fixtures" / "lane_driver" / "fake_agent.py"
EXAMPLE = paths.package_dir() / "models" / "routes" / "local.example.toml"
SECRET = "sk-test-0123456789abcdef"
TEMPLATE = (
    '[template.cl]\nharness = "claude"\nroute = "lan-vllm"\nfamily = "deepseek"\n'
    "budget_usd = 1.0\ntrust = 1\nprice_in = 1.0\nprice_out = 2.0\n"
)
WRAPPER = """#!{py}
import os, sys, time
if "--version" in sys.argv:
    print("2.1.0"); sys.exit(0)
hold = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hold")
while os.path.exists(hold):  # silent until the test lets it speak (teardown removes the file)
    time.sleep(0.05)
os.execv({py!r}, [{py!r}, {fake!r}, {recording!r}, "--read-stdin"{hang}])
"""


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for v in ("DDFLOW_AGENT", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "DDFLOW_SPAWN_DEPTH"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("LAN_ENDPOINT_KEY", SECRET)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    (tmp_path / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n")


def _cfg(repo: Path, section: str = "spawn", **knobs) -> None:
    """Set knobs of one section in the project config (a later call overrides an earlier one)."""
    path = repo / ".ddflow" / "config.toml"
    have = tomllib.loads(path.read_text()) if path.exists() else {}
    have.setdefault(section, {}).update(knobs)
    body = "".join(
        f"[{name}]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in tbl.items()) + "\n"
        for name, tbl in have.items()
        if isinstance(tbl, dict)
    )
    path.write_text(body)


def _stop_all(repo: Path) -> None:
    """Teardown: the fake agent hangs on purpose, so end every lane's process groups."""
    for e in REG.entries(repo):
        for pid in (e.supervisor_pid, e.lane_pid):
            if pid and J.alive(pid):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass


@pytest.fixture
def proj(repo, monkeypatch, tmp_path):
    """An initialised project: an approved template `cl`, a fake `claude` on PATH, item X-1."""
    run_cli(repo, "init")
    d = repo / ".ddflow" / "harnesses.d"
    d.mkdir(parents=True, exist_ok=True)
    (d / "claude.toml").write_text(CLAUDE.format(rank=HR.get("claude").rank, extra=""))
    rules = repo / Config().lanes.stream_rules_dir
    rules.mkdir(parents=True, exist_ok=True)
    (rules / "claude.toml").write_text(STREAM_RULES)
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "models.toml").write_text(
        EXAMPLE.read_text().replace('s = "unverified"', 's = "verified"')
    )
    (local / "lane-templates.toml").write_text(TEMPLATE)
    _wrapper(tmp_path, hang=True)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    _cfg(repo, enabled=True)
    run_cli(repo, "task", "add", "X-1", "--title", "work", "--globs", "src/x/*.py")
    approve(repo)
    yield repo
    (tmp_path / "hold").unlink(missing_ok=True)
    _stop_all(repo)


def _wrapper(tmp_path: Path, hang: bool, ignore_int: bool = False) -> None:
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    rec = tmp_path / "recording.jsonl"
    rec.write_text(RECORDING)
    p = b / "claude"
    p.write_text(
        WRAPPER.format(
            py=sys.executable, fake=str(FAKE_AGENT), recording=str(rec),
            hang=(', "--hang"' if hang else "") + (', "--ignore-int"' if ignore_int else ""),
        )
    )  # fmt: skip
    p.chmod(0o755)


def approve(repo: Path, template: str = "cl") -> None:
    """A person's approval of the template at its current digest (an `approval.granted` event)."""
    tpl, _ = T.load(repo / ".ddflow" / "local" / "lane-templates.toml", repo)
    t = tpl[template]
    EventLog(repo, "operator").append(
        "approval.granted", t.subject,
        {"subject": t.subject, "digest": t.digest(), "human": True, "user": "op", "host": "h",
         "token_hash": "", "note": ""},
    )  # fmt: skip


def spawn(repo: Path, *argv: str, agent: str = ""):
    code, out, err = run_cli(repo, "--json", "spawn", *argv, agent=agent)
    return code, (json.loads(out) if out.strip().startswith("{") else {}), out + err


def run(repo: Path, item: str = "X-1", **kw):
    return spawn(repo, "--run", "--template", "cl", "--item", item, **kw)


# --- the falsifier ----------------------------------------------------------------------------


def test_the_lane_outlives_the_parent_and_status_reads_its_events(proj, tmp_path):
    """The agent says nothing until the verb has returned, so a verb that waited for the lane would
    never return (`run_cli`'s ceiling ends it): the ORDER is the proof, not the seconds, which
    measure the host (Bad16157498). A wait with a bound of its own is the next test's."""
    (tmp_path / "hold").touch()
    code, got, raw = run(proj)
    assert code == 0, raw
    got = got["lane"]  # the run's lane object (id, pid, log, worktree, holder, ...)
    for key in ("id", "pid", "log", "worktree", "holder"):
        assert got.get(key), f"{key} missing from {got}"
    lane = got["id"]
    assert got["holder"] == lane and J.alive(got["pid"])  # the parent has exited; the lane runs on
    assert Path(got["worktree"]).is_dir()

    def events_seen() -> list[str]:
        _c, st, _r = spawn(proj, "status", lane)
        return [e["event"] for e in st["lane"].get("events", [])]

    assert events_seen() == []  # the verb returned before the agent said a word
    (tmp_path / "hold").unlink()
    wait_until(lambda: events_seen() == ["started", "usage"], scaled(30))
    assert events_seen() == ["started", "usage"]
    _c, st, _r = spawn(proj, "status", lane)
    st = st["lane"]
    assert st["state"] == "running" and st["lane_pid"] and J.alive(st["lane_pid"])
    assert SECRET not in json.dumps(st) and SECRET not in Path(got["log"]).read_text()
    # the lease is the lane's, taken before the start
    assert lane_holder(proj, "X-1") == lane
    assert lane in run_cli(proj, "lanes")[1]


def test_the_run_verb_does_not_sleep_once_the_supervisor_is_launched(proj, monkeypatch):
    """ "Returns at once", counted: after the launch nothing is left to wait for, so any sleep (a
    bounded watch of the job, say) fails here, however fast or slow the host is."""
    launched, real_sleep, me = [], time.sleep, threading.get_ident()

    def launch(command, *_a, **_kw):
        launched.append(command)
        return os.getpid()  # a live process with an empty log: a watch would have to poll

    def sleep(seconds):
        if launched and threading.get_ident() == me:
            raise AssertionError(f"the run verb slept {seconds}s after launching the supervisor")
        real_sleep(seconds)

    monkeypatch.setattr(J, "launch", launch)
    monkeypatch.setattr(time, "sleep", sleep)
    got = SR.run(proj, template="cl", item="X-1", agent="boss")
    assert got.exit == 0, got.reason
    assert len(launched) == 1 and SR.SUPERVISOR in launched[0]


def test_a_slow_host_does_not_fail_the_falsifier(proj, monkeypatch, tmp_path):
    """Bad16157498: at load 90-125 a healthy `spawn --run` took 10 to 28 s of wall time, over the
    falsifier's fixed bound. Here the clock says it took two minutes; the verdict must not change."""
    real_run, real_clock, late = run, time.monotonic, [0.0]

    def slow_run(*a, **kw):
        got = real_run(*a, **kw)
        late[0] += 120.0
        return got

    monkeypatch.setattr(time, "monotonic", lambda: real_clock() + late[0])
    monkeypatch.setitem(globals(), "run", slow_run)
    test_the_lane_outlives_the_parent_and_status_reads_its_events(proj, tmp_path)


# --- refusals: each starts nothing and claims nothing ----------------------------------------


def _nothing_started(repo: Path, item: str = "X-1") -> None:
    assert REG.entries(repo) == []
    assert lane_holder(repo, item) == ""


def lane_holder(repo: Path, item: str) -> str:
    _c, out, _e = run_cli(repo, "--json", "show", item)
    return (json.loads(out).get("lease") or {}).get("holder", "") if out.strip() else ""


def test_it_is_off_by_default(proj):
    _cfg(proj, enabled=False)
    code, _got, raw = run(proj)
    assert code == 3 and "spawn.enabled" in raw
    _nothing_started(proj)


def test_the_kill_file_refuses_a_run(proj):
    (proj / ".ddflow" / "local" / "spawn.off").write_text("")
    code, _got, raw = run(proj)
    assert code == 3 and "spawn.off" in raw
    _nothing_started(proj)


def test_an_unapproved_template_is_refused_naming_the_approval(proj):
    p = proj / ".ddflow" / "local" / "lane-templates.toml"
    p.write_text(TEMPLATE.replace("budget_usd = 1.0", "budget_usd = 1.5"))  # a new digest
    code, _got, raw = run(proj)
    assert code == 3 and "approv" in raw
    _nothing_started(proj)


def test_an_unset_key_name_is_refused_naming_only_the_name(proj, monkeypatch):
    monkeypatch.delenv("LAN_ENDPOINT_KEY")
    code, _got, raw = run(proj)
    assert code == 3 and "LAN_ENDPOINT_KEY" in raw and SECRET not in raw
    _nothing_started(proj)


def test_the_total_budget_cap_refuses(proj):
    _cfg(proj, max_total_budget_usd=0.5)
    code, _got, raw = run(proj)
    assert code == 3 and "max_total_budget_usd" in raw
    _nothing_started(proj)


def test_a_worker_may_not_spawn_depth_one(proj):
    code, got, raw = run(proj)
    assert code == 0, raw
    run_cli(proj, "task", "add", "X-2", "--title", "more", "--globs", "src/y/*.py")
    code, _g, raw = run(proj, "X-2", agent=got["lane"]["id"])  # the caller IS a live worker
    assert code == 3 and "max_depth" in raw
    assert len(REG.entries(proj)) == 1


def test_children_per_master_are_capped(proj):
    _cfg(proj, max_children=1)
    code, _g, raw = run(proj)
    assert code == 0, raw
    run_cli(proj, "task", "add", "X-2", "--title", "more", "--globs", "src/y/*.py")
    code, _g, raw = run(proj, "X-2")
    assert code == 3 and "max_children" in raw
    assert len(REG.entries(proj)) == 1


def test_a_full_endpoint_refuses(proj):
    cat = modelreg.load(local_dir=proj / ".ddflow" / "local")
    pools = LN.resolved_pools(cat, "lan-vllm", "", Config().lanes.endpoint_slots)
    assert pools, "the example route has a pool"
    with contextlib.ExitStack() as held:
        for _ in range(pools[0].limit):  # every slot of the route's pool is busy
            held.enter_context(CAP.acquire(pools, 0))
        code, _g, raw = run(proj)
    assert code == 3 and "slot" in raw
    _nothing_started(proj)


# --- the lane's own end -----------------------------------------------------------------------


def test_a_lane_that_ends_writes_one_lane_ended_event_and_frees_its_slot(proj, tmp_path):
    _wrapper(tmp_path, hang=False)
    code, got, raw = run(proj)
    assert code == 0, raw
    lane = got["lane"]["id"]

    def state() -> str:
        return spawn(proj, "status", lane)[1]["lane"].get("state", "")

    wait_until(lambda: state() == "ended", scaled(30))
    ended = [
        json.loads(ln)
        for f in (proj / ".ddflow" / "events").glob("*.jsonl")
        for ln in f.read_text().splitlines()
        if '"lane.ended"' in ln
    ]
    mine = [e["data"] for e in ended if e["data"].get("lane") == lane]
    assert len(mine) == 1 and mine[0]["class"] == "no_result", (
        ended
    )  # ONE event, by the supervisor; the fake stream has no settled event
    assert SECRET not in json.dumps(ended)
    # the endpoint slot is free again: a second lane is admitted
    run_cli(proj, "task", "add", "X-3", "--title", "again", "--globs", "src/z/*.py")
    code, _g, raw = run(proj, "X-3")
    assert code == 0, raw


def test_the_drained_usage_events_feed_the_budget_stop(proj, tmp_path):
    """A usage event over the template's budget_usd interrupts the (hanging) lane: the lane ends
    as `budget_stopped`, through the same `budgetstop.enforce` the contract documents."""
    (tmp_path / "recording.jsonl").write_text(
        json.dumps({"type": "system", "subtype": "init", "session_id": "s-1"}) + "\n"
        + json.dumps({"type": "result", "cost": 5.0}) + "\n"
    )  # fmt: skip
    (proj / Config().lanes.stream_rules_dir / "claude.toml").write_text(
        STREAM_RULES.replace('tokens = "usage.total_tokens"', 'cost = "cost"')
    )
    code, got, raw = run(proj)
    assert code == 0, raw
    lane = got["lane"]["id"]
    wait_until(lambda: spawn(proj, "status", lane)[1]["lane"].get("state") == "ended", scaled(30))
    ended = [
        json.loads(ln)["data"]
        for f in (proj / ".ddflow" / "events").glob("*.jsonl")
        for ln in f.read_text().splitlines()
        if '"lane.ended"' in ln and lane in ln
    ]
    assert [e["class"] for e in ended if e.get("lane") == lane] == ["budget_stopped"], ended


# --- the registry is read defensively (review findings on bounded reads, types and a dead start) -


def test_a_registry_file_that_is_not_ours_reads_as_missing(tmp_path):
    REG.write(REG.Entry(lane="ok-1", repo=str(tmp_path), started_at=5.0))
    d = REG.directory(tmp_path)
    (d / "big-1.json").write_text(
        json.dumps({"lane": "big-1", "pad": "x" * (REG.MAX_ENTRY_BYTES + 1)})
    )
    (d / "typed-1.json").write_text(json.dumps({"lane": "typed-1", "started_at": "0"}))
    (d / "named-1.json").write_text(json.dumps({"lane": "other"}))  # the name must match the file
    assert [e.lane for e in REG.entries(tmp_path)] == [
        "ok-1"
    ]  # one bad file cannot poison the list
    assert REG.read(tmp_path, "typed-1") is None and REG.read(tmp_path, "big-1") is None


def test_a_start_that_never_recorded_its_supervisor_stops_counting_after_the_grace(tmp_path):
    e = REG.Entry(lane="s-1", repo=str(tmp_path), started_at=100.0)  # starting, no supervisor pid
    assert REG.live(e, now=100.0 + REG.STARTING_GRACE_S - 1)
    assert not REG.live(e, now=100.0 + REG.STARTING_GRACE_S + 1)


def test_a_lane_that_cannot_start_records_one_refused_end_and_frees_the_item(
    proj, monkeypatch, tmp_path
):
    """The binary is not installed: the supervisor's launch is refused AFTER the claim. The lane
    ends as `refused` (one `lane.ended`), the registry says failed and the item is released."""
    (tmp_path / "bin" / "claude").unlink()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    code, got, raw = run(proj)
    assert code == 0, raw
    lane = got["lane"]["id"]
    wait_until(lambda: spawn(proj, "status", lane)[1]["lane"].get("state") == "failed", scaled(30))
    st = spawn(proj, "status", lane)[1]["lane"]
    assert st["state"] == "failed" and "claude" in st["detail"], st
    ended = [
        json.loads(ln)["data"]
        for f in (proj / ".ddflow" / "events").glob("*.jsonl")
        for ln in f.read_text().splitlines()
        if '"lane.ended"' in ln and lane in ln
    ]
    assert [e["class"] for e in ended if e.get("lane") == lane] == ["refused"], ended
    assert lane_holder(proj, "X-1") == ""  # released, not left claimed by a lane that never ran


def test_an_agent_that_ignores_the_budget_interrupt_is_stopped_after_the_grace(proj, tmp_path):
    """`enforce` interrupts once; an agent that ignores SIGINT would run on past its budget, so the
    supervisor escalates to the contract's stop after `swarm.budget_stop_grace_s`."""
    _wrapper(tmp_path, hang=True, ignore_int=True)
    (tmp_path / "recording.jsonl").write_text(
        json.dumps({"type": "system", "subtype": "init", "session_id": "s-1"}) + "\n"
        + json.dumps({"type": "result", "cost": 5.0}) + "\n"
    )  # fmt: skip
    (proj / Config().lanes.stream_rules_dir / "claude.toml").write_text(
        STREAM_RULES.replace('tokens = "usage.total_tokens"', 'cost = "cost"')
    )
    _cfg(proj, "swarm", budget_stop_grace_s=1.0)
    code, got, raw = run(proj)
    assert code == 0, raw
    lane = got["lane"]["id"]
    wait_until(lambda: spawn(proj, "status", lane)[1]["lane"].get("state") == "ended", scaled(60))
    st = spawn(proj, "status", lane)[1]["lane"]
    assert st["state"] == "ended" and not J.alive(st["lane_pid"]), st


def test_a_refused_plan_lists_its_refusals_at_the_top_level_too(repo):
    run_cli(repo, "init")
    code, got, raw = spawn(
        repo, "--plan", "--worker", "nonesuch", "--model", "m", "--master", "person"
    )
    assert code == 3, raw
    assert got["refused"] and got["refused"] == got["plan"]["refused"], got
