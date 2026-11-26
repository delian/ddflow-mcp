"""AA-any2any-acceptance: any master plans, starts, watches, stops and reads any worker; FAKE agents only.

The pair matrix of decision D-any-to-any-answers-2026-11-26 (research .ddflow/local/research-any-to-any/
report.md): masters {person, claude, kilo, opencode} x workers {claude, kilo, opencode, hermes}. Fake
executables (tests/fixtures/fake_agents/fake_agent.py) stand in for every agent: each prints its
harness's recorded stream shape and records what ddflow handed it. No real agent, model or network; the
SHIPPED descriptors and stream rules are what is tested (no project override).

What is pinned, in order:
1. `spawn --plan`: ready, no unrendered `{placeholder}` in the argv, cwd the item's worktree, and the
   supervised `spawn --run` offered when an approved template exists.
2. `spawn --run` from a person-approved template: the lane is registered under the master that started
   it, gets a private home holding the ddflow MCP door, runs in the claimed worktree; `spawn status`
   goes running -> ended with ONE `lane.ended`; `spawn stop` interrupts, then stops.
3. The worker's final message comes back to the master.
4. A usage stream over the template's budget_usd ends the lane `budget_stopped`.
5. A worker with no launchable descriptor (gemini, copilot) is refused with the exact next call.
Four ways: the CLI here, and the EXISTING ddflow_spawn MCP tool over a real stdio server (no new tool).

Parts that wait on another lane's item are STRICT xfails naming the item: when it merges the xfail
starts passing, which fails the suite, so it is removed then and cannot be forgotten.
FALSIFIER: the hermes plan argv contains '{prompt_file}' (the hermes plan cases fail on today's code).
"""

from __future__ import annotations

import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "fake_agents"))
sys.path.insert(0, str(Path(__file__).resolve().parent / "compat" / "mcp"))
import fake_agent as FA
from _cli_helpers import run_cli
from _wait import scaled, wait_until
from stdio_wire import ROOT, Wire

from ddflow.infra import paths
from ddflow.infra.log import EventLog
from ddflow.services import jobs as J
from ddflow.services.lanes import launch_template as T
from ddflow.services.lanes import registry as REG
from ddflow.services.swarm import lanehooks as LH
from ddflow.services.swarm import lanehooks_plugin as PL

MASTERS = ("person", "claude", "kilo", "opencode")
WORKERS = ("claude", "kilo", "opencode", "hermes")
#: codex left this list with P-agent-parity.descriptor-data.codex (its [headless] is launchable);
#: joining WORKERS is P-agent-parity.matrix-test (fake codex stream shape in the matrix).
UNLAUNCHABLE = ("gemini", "copilot")
EXAMPLE = paths.package_dir() / "models" / "routes" / "local.example.toml"
KEY_NAME = "LAN_ENDPOINT_KEY"  # the example route's key variable; a dummy value, never a real key
PLACEHOLDER = re.compile(r"\{[A-Za-z0-9_.-]+\}")  # {prompt_file}, {promptFile}, {item.id}, {p-2}
ITEM = "X-1"

PLAN_FIXES = "AA-spawn-plan-fixes"
RESULT = "AA-spawn-result"
CLAUDE_RULES = "AA-claude-stream-rules"
COST_ESTIMATE = "XA-cost-estimate"
DROPPED_TEMPLATE = "B539e13e9db"


def waits(item: str, why: str):
    return pytest.mark.xfail(strict=True, reason=f"waits on {item}: {why}")


def pair(master: str, worker: str, *marks):
    return pytest.param(master, worker, id=f"{master}->{worker}", marks=marks)


# --- the project: fakes on PATH, the example route, one approved template per worker ------------


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for v in ("DDFLOW_AGENT", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "DDFLOW_SPAWN_DEPTH"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv(KEY_NAME, "dummy-value-for-the-fake")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    (tmp_path / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n")


def _template(name: str, harness: str, budget: float = 1.0) -> str:
    return (
        f'[template.{name}]\nharness = "{harness}"\nroute = "lan-vllm"\nfamily = "deepseek"\n'
        f"budget_usd = {budget}\ntrust = 1\nprice_in = 1.0\nprice_out = 2.0\n\n"
    )


def _grant(repo: Path, subject: str, digest: str) -> None:
    """A person's approval (an `approval.granted` event, as `ddflow lanes approve` writes it)."""
    EventLog(repo, "operator").append(
        "approval.granted", subject,
        {"subject": subject, "digest": digest, "human": True, "user": "op", "host": "h",
         "token_hash": "", "note": ""},
    )  # fmt: skip


class Proj:
    def __init__(self, repo: Path, rec: Path):
        self.repo, self.rec = repo, rec

    def templates(self, *pairs: tuple[str, str]) -> None:
        """Write templates (name, harness) and approve every valid one at its digest."""
        f = self.repo / ".ddflow" / "local" / "lane-templates.toml"
        f.write_text("".join(_template(n, h) for n, h in pairs))
        tpl, _notes = T.load(f, self.repo)
        for t in tpl.values():
            _grant(self.repo, t.subject, t.digest())

    def spawn(self, *argv: str, agent: str = "") -> tuple[int, dict, str]:
        code, out, err = run_cli(self.repo, "--json", "spawn", *argv, agent=agent)
        return code, (json.loads(out) if out.strip().startswith("{") else {}), out + err

    def status(self, lane: str) -> dict:
        return self.spawn("status", lane)[1].get("lane", {})

    def wait_state(self, lane: str, *states: str, s: float = 60) -> dict:
        wait_until(lambda: self.status(lane).get("state") in states, scaled(s))
        return self.status(lane)

    def ended(self, lane: str) -> list[dict]:
        return [
            json.loads(ln)["data"]
            for f in (self.repo / ".ddflow" / "events").glob("*.jsonl")
            for ln in f.read_text().splitlines()
            if '"lane.ended"' in ln and lane in ln
        ]

    def person(self) -> str:
        """The person's default identity: the agent of the `task.added` the fixture ran with no
        --agent (what a person at a terminal is recorded as)."""
        for f in (self.repo / ".ddflow" / "events").glob("*.jsonl"):
            for ln in f.read_text().splitlines():
                e = json.loads(ln)
                if e.get("kind") == "task.added" and e.get("subject") == ITEM:
                    return e["agent"]
        raise AssertionError("no task.added for the fixture's item")

    def start(self, worker: str, master_agent: str = "", item: str = ITEM) -> str:
        code, got, raw = self.spawn(
            "--run", "--template", worker, "--item", item, agent=master_agent
        )
        assert code == 0, raw
        return got["lane"]["id"]


def _stop_all(repo: Path) -> None:
    """Teardown: a hanging fake must not outlive the test."""
    for e in REG.entries(repo):
        for pid in (e.supervisor_pid, e.lane_pid):
            if pid and J.alive(pid):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass


@pytest.fixture
def proj(repo, monkeypatch, tmp_path):
    """An initialised project, [spawn] enabled, the fakes first on PATH, task X-1, every lane-hook
    plugin consent granted (a person's act, recorded as the approval event)."""
    rec = tmp_path / "rec"
    FA.install(tmp_path / "bin", rec, (*WORKERS, *UNLAUNCHABLE))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    run_cli(repo, "init")
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "models.toml").write_text(
        EXAMPLE.read_text().replace('s = "unverified"', 's = "verified"')
    )
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text() + "\n[spawn]\nenabled = true\nmax_children = 8\n")
    for h in WORKERS:
        _grant(repo, LH.consent_subject(h), PL.digest())
    run_cli(repo, "task", "add", ITEM, "--title", "work", "--globs", "src/x/*.py")
    yield Proj(repo, rec)
    _stop_all(repo)


def _plan(p: Proj, master: str, worker: str) -> dict:
    code, got, raw = p.spawn(
        "--plan", "--worker", worker, "--master", master, "--model", "m1", "--item", ITEM
    )
    assert code == 0, raw
    return got["plan"]


# --- 1. the plan, every master x every worker ----------------------------------------------------


def _plan_pairs():
    for m in MASTERS:
        for w in WORKERS:
            marks = (waits(PLAN_FIXES, "{prompt_file} is not rendered in the hermes argv"),)
            yield pair(m, w, *(marks if w == "hermes" else ()))


@pytest.mark.parametrize(("master", "worker"), list(_plan_pairs()))
def test_the_plan_is_ready_and_fully_rendered(proj, master, worker):
    plan = _plan(proj, master, worker)
    assert plan["ready"] and not plan["refused"], plan["refused"]
    if plan["route"] == "native":  # same harness: the master's own subagent call, no argv
        assert master == worker and plan["instruct"]["native_call"]["tool"]
        return
    assert plan["route"] == "process", plan["route"]
    argv = (plan.get("launch") or plan["agent_action"])["argv"]
    assert Path(argv[0]).name == worker
    assert not [a for a in argv if PLACEHOLDER.search(a)], argv
    want_mode = "spawn" if master == "person" else "instruct"
    assert plan["mode"] == want_mode


@pytest.mark.parametrize(
    ("master", "worker"),
    [
        pair(m, w, waits(PLAN_FIXES, "instruct argv cwd is the main checkout"))
        for m in MASTERS
        for w in WORKERS
        if m != w
    ],
)
def test_the_plan_runs_the_worker_in_the_items_worktree(proj, master, worker):
    plan = _plan(proj, master, worker)
    cwd = (plan.get("launch") or plan["agent_action"])["cwd"]
    assert cwd != str(proj.repo.resolve()) and ITEM in cwd, cwd


@pytest.mark.parametrize(
    ("master", "worker"),
    [
        pair(m, w, waits(PLAN_FIXES, "run.available is always false"))
        for m in MASTERS
        for w in WORKERS
    ],
)
def test_with_an_approved_template_the_plan_offers_the_supervised_run(proj, master, worker):
    proj.templates((worker, worker))
    plan = _plan(proj, master, worker)
    assert plan["run"]["available"], plan["run"]
    assert f"spawn --run --template {worker} --item {ITEM}" in json.dumps(plan["run"])


# --- 2. run, status, stop, every master x every worker -------------------------------------------


def _master_agent(master: str) -> str:
    return "" if master == "person" else f"{master}-lead"


@pytest.mark.parametrize(("master", "worker"), [pair(m, w) for m in MASTERS for w in WORKERS])
def test_run_supervises_the_worker_to_one_end(proj, master, worker):
    proj.templates((worker, worker))
    lane = proj.start(worker, _master_agent(master))
    st = proj.wait_state(lane, "ended", "failed", "gone")
    assert st["state"] == "ended", st
    entry = REG.read(proj.repo, lane)
    assert entry.master == (_master_agent(master) or proj.person()), entry.master
    assert len(proj.ended(lane)) == 1, proj.ended(lane)
    seen = FA.record(proj.rec, worker)
    assert seen, f"the fake {worker} never ran"
    # the claimed worktree, never the operator's checkout
    assert seen["cwd"] == st["worktree"] and ITEM in st["worktree"]
    assert Path(st["worktree"]).resolve() != proj.repo.resolve()
    # a private home, under the lane's registry directory, holding the ddflow MCP door
    home = seen["env"]["HOME"]
    assert home == entry.home and lane in home
    door = {**seen["home_files"], **seen["hermes_home_files"], **seen["files"]}
    assert any("mcp" in text.lower() and lane in text for text in door.values()), list(door)
    assert seen["env"]["DDFLOW_AGENT"] == lane
    assert "dummy-value-for-the-fake" not in json.dumps(st)


@pytest.mark.parametrize(
    "worker",
    [
        pytest.param(
            w,
            marks=(waits(CLAUDE_RULES, "no claude stream rules: no events"),)
            if w == "claude"
            else (),
        )
        for w in WORKERS
    ],
)
def test_status_shows_the_workers_events(proj, worker):
    proj.templates((worker, worker))
    lane = proj.start(worker, "claude-lead")
    st = proj.wait_state(lane, "ended", "failed", "gone")
    events = [e["event"] for e in st["events"]]
    assert events[:1] == ["started"] and ({"usage", "settled"} & set(events)), events


@pytest.mark.parametrize("worker", WORKERS)
def test_stop_interrupts_then_stops_a_running_worker(proj, worker):
    FA.set_mode(proj.rec, worker, "ignore-int")  # the interrupt alone would not end it
    cfg = proj.repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text() + "\n[lanes]\nstop_grace_s = 1\n")
    proj.templates((worker, worker))
    lane = proj.start(worker, "kilo-lead")
    st = proj.wait_state(lane, "running", s=30)
    wait_until(lambda: proj.status(lane).get("lane_pid"), scaled(30))
    agent_pid = proj.status(lane)["lane_pid"]
    code, got, raw = proj.spawn("stop", lane)
    assert code == 0 and got["lane"]["id"] == lane, raw
    st = proj.wait_state(lane, "ended")
    assert not J.alive(agent_pid), st
    assert [e["class"] for e in proj.ended(lane)] == ["operator_stopped"], proj.ended(lane)


# --- 3. the final message comes back ---------------------------------------------------------------


def _find(obj, key: str):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            if (got := _find(v, key)) is not None:
                return got
    if isinstance(obj, list):
        for v in obj:
            if (got := _find(v, key)) is not None:
                return got
    return None


@pytest.mark.parametrize(
    "worker",
    [
        pytest.param(
            w,
            marks=(waits(RESULT, "spawn status --result does not exist"),),
        )
        for w in WORKERS
    ],
)
def test_the_workers_final_message_comes_back_to_the_master(proj, worker):
    proj.templates((worker, worker))
    lane = proj.start(worker, "opencode-lead")
    proj.wait_state(lane, "ended", "failed", "gone")
    code, got, raw = proj.spawn("status", lane, "--result")
    assert code == 0, raw
    assert FA.final(worker) in str(_find(got, "final_message")), raw


# --- 4. the budget stop ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "worker",
    [
        pytest.param("claude", marks=waits(CLAUDE_RULES, "no claude usage events: cap unenforced")),
        "kilo",
        "opencode",
        pytest.param("hermes", marks=waits(COST_ESTIMATE, "hermes reports tokens only, no USD")),
    ],
)
def test_usage_over_budget_stops_the_worker(proj, worker):
    FA.set_mode(proj.rec, worker, "budget")  # replays a 5 USD (or 50M token) usage, then hangs
    proj.templates((worker, worker))
    lane = proj.start(worker, "claude-lead")
    proj.wait_state(lane, "ended", "failed", "gone", s=90)
    assert [e["class"] for e in proj.ended(lane)] == ["budget_stopped"], proj.ended(lane)


# --- 5. workers ddflow cannot launch yet are refused with the next call -----------------------------


@pytest.mark.parametrize("worker", UNLAUNCHABLE)
def test_an_unlaunchable_worker_is_refused_and_nothing_starts(proj, worker):
    proj.templates((worker, worker))
    code, got, raw = proj.spawn("--run", "--template", worker, "--item", ITEM, agent="claude-lead")
    assert code == 3, raw
    assert got["refused"] and all(r["next"] for r in got["refused"]), got
    assert REG.entries(proj.repo) == [] and not FA.record(proj.rec, worker)


@pytest.mark.parametrize(
    "worker",
    [
        pytest.param(w, marks=waits(DROPPED_TEMPLATE, "the refusal says no template"))
        for w in UNLAUNCHABLE
    ],
)
def test_the_refusal_names_the_missing_launch_facts_and_the_exact_next_call(proj, worker):
    proj.templates((worker, worker))
    _code, got, raw = proj.spawn("--run", "--template", worker, "--item", ITEM)
    text = json.dumps(got["refused"])
    assert "headless" in text and f"harness show {worker}" in text, raw


# --- four ways: the same verbs through the existing ddflow_spawn MCP tool --------------------------


class _Mcp(Wire):
    """The raw stdio client, connected as the master ``agent`` (Wire itself names one fixed agent)."""

    def __init__(self, repo: Path, agent: str):
        env = {**os.environ, "PYTHONPATH": str(ROOT), "DDFLOW_AGENT": agent}
        self.p = subprocess.Popen(
            [sys.executable, "-m", "ddflow", "--repo", str(repo), "mcp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            env=env,
        )  # fmt: skip
        self.lines = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self._id = 0

    def spawn(self, **arguments) -> dict:
        reply = self.request("tools/call", {"name": "ddflow_spawn", "arguments": arguments})
        res = reply.get("result") or {}
        if res.get("structuredContent"):
            return res["structuredContent"]
        text = "".join(c.get("text", "") for c in res.get("content", []))
        return json.loads(text) if text.strip().startswith("{") else {"raw": reply}


@pytest.fixture
def mcp(proj):
    w = None

    def open_(agent: str) -> _Mcp:
        nonlocal w
        w = _Mcp(proj.repo, agent)
        w.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "aa-test", "version": "0"}})  # fmt: skip
        w.notify("notifications/initialized")
        return w

    yield open_
    if w is not None:
        w.close()


def test_an_mcp_master_plans_runs_watches_and_stops_a_worker(proj, mcp):
    """kilo master (MCP client) -> opencode worker, over the existing ddflow_spawn tool."""
    w = mcp("kilo-lead")
    got = w.spawn(plan=True, worker="opencode", master="kilo", model="m1", item=ITEM)
    assert got.get("plan", {}).get("ready"), got
    FA.set_mode(proj.rec, "opencode", "hang")
    proj.templates(("opencode", "opencode"))
    got = w.spawn(run=True, template="opencode", item=ITEM)
    lane = got.get("lane", {}).get("id")
    assert lane, got
    assert REG.read(proj.repo, lane).master == "kilo-lead"
    wait_until(
        lambda: w.spawn(verb="status", lane=lane)["lane"].get("state") == "running", scaled(30)
    )
    got = w.spawn(verb="stop", lane=lane)
    assert got.get("lane", {}).get("id") == lane, got
    deadline = time.monotonic() + scaled(60)
    while (
        time.monotonic() < deadline
        and w.spawn(verb="status", lane=lane)["lane"]["state"] != "ended"
    ):
        time.sleep(0.5)
    assert [e["class"] for e in proj.ended(lane)] == ["operator_stopped"]


def test_no_new_always_listed_mcp_tool(proj, mcp):
    """The verbs ride on ddflow_spawn / ddflow_admin action=spawn; the lean list does not grow."""
    w = mcp("claude-lead")
    names = {t["name"] for t in w.request("tools/list")["result"]["tools"]}
    assert "ddflow_spawn" not in names and not any("any2any" in n for n in names), sorted(names)
