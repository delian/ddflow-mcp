"""SU-e2e-test: a real ddflow is upgraded under a live stdio connection.

Each test has a COPY of the whole package, and runs its real shim and real worker for a scripted
client. The upgrade is an edit of the copy's source. Two things are then compared: what the client
went through (its connection, the tools it holds against those a new connection is given), and what
`ddflow upgrade --status` of the same copy says of that server. Nothing here looks for, signals or
restarts a server that the test did not start.

`test_a_real_agent_client` runs an installed agent CLI, which needs its owner's account and costs a
model call. It is off unless MCP_E2E_REAL_CLIENT names the client; it has never been run by the
suite, and a skip says nothing of real clients."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from _cli_helpers import run_cli
from _templates import installed_project
from hard_restart_support import NEW_PING, OLD_PING

GOVERNS = ("ddflow/mcpshim/**", "ddflow/api/upgrade_live.py", "ddflow/surfaces/ifacelive.py")
pytestmark = pytest.mark.skipif(
    not Path(f"/proc/self/task/{os.getpid()}/children").exists(),
    reason="reads the shim's children from /proc, which this system does not have",
)
ROOT = Path(__file__).resolve().parents[1]
REAL = os.environ.get("MCP_E2E_REAL_CLIENT", "")

LISTS_AGAIN = {"name": "kilo", "version": "9.0"}  # takes the whole new list when told
KEEPS_FORMS = {"name": "claude-code", "version": "2.1.400"}  # ... but not a known tool's new schema
NEVER_LISTS = {"name": "codex-mcp-client", "version": "1.0"}

DIRECT = '_LEAN_DIRECT = ("ddflow_companions",)'
SCHEMA = '"inputSchema": _schema(s),'


def edit(pkg: Path, file: str, old: str, new: str) -> None:
    text = (pkg / file).read_text()
    assert text.count(old) == 1, (file, old)
    (pkg / file).write_text(text.replace(old, new))


def nothing_seen(pkg):
    path = pkg / "services" / "waiting.py"
    path.write_text(path.read_text() + "\n# another version\n")


def tool_added(pkg):
    edit(pkg, "surfaces/tools/profiles.py", DIRECT, DIRECT.replace(",)", ', "ddflow_release")'))


def tool_removed(pkg):
    edit(pkg, "surfaces/tools/profiles.py", DIRECT, "_LEAN_DIRECT = ()")


def argument_demanded(pkg):
    new = '"inputSchema": {**_schema(s), "required": [*_schema(s).get("required", []), "new_one"]},'
    edit(pkg, "surfaces/mcp/_handlers.py", SCHEMA, new)


def shim_changed(pkg):
    edit(pkg, "mcpshim/shim.py", OLD_PING, NEW_PING)


class Install:
    """A ddflow of the test's own, and a project that uses it."""

    def __init__(self, tmp: Path, repo: Path):
        self.repo, self.pkg = repo, tmp / "site" / "ddflow"
        self.log = tmp / "calls.txt"  # each tool call, and whether `tool_added` was in by then
        shutil.copytree(ROOT / "ddflow", self.pkg)
        # a call that lasts until a file is there, for the calls in flight, and the log
        edit(
            self.pkg,
            "surfaces/worker.py",
            "        reply = long_runs.call",
            "        while (hold := (msg.get('params') or {}).get('hold')) and not Path(hold).exists():\n"
            "            Path(hold + '.held').touch()\n"
            "            __import__('time').sleep(0.02)\n"
            "        if msg.get('method') == 'tools/call':\n"
            "            from .tools.profiles import direct_tools\n"
            "            new = 'ddflow_release' in direct_tools('lean')\n"
            f"            with open({str(self.log)!r}, 'a') as log:\n"
            "                print(msg['params'].get('name'), 'new' if new else 'old', file=log)\n"
            "        reply = long_runs.call",
        )
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("DDFLOW_")}
        self.env["PYTHONPATH"] = str(self.pkg.parent)
        self.clients: list[Client] = []

    def connect(self, info) -> Client:
        return Client(self, info)

    def helped(self) -> list[str]:
        """Which code served each call of ddflow_help, in order: "old" or "new"."""
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [ln.split()[1] for ln in lines if ln.startswith("ddflow_help ")]

    def judgement(self, client) -> dict:
        out = subprocess.run(
            [sys.executable, "-P", "-m", "ddflow", "--repo", str(self.repo), "--json", "upgrade",
             "--status"],
            env=self.env, cwd=self.repo, capture_output=True, text=True, timeout=300,
        )  # fmt: skip
        assert out.stdout.startswith("{"), out.stderr[-800:]
        rows = json.loads(out.stdout)["servers"]
        return next(r for r in rows if r["pid"] == client.proc.pid)

    def close(self):
        stuck = [c.proc.pid for c in self.clients if not c.close()]
        assert not stuck, "a shim that outlives its client"


class Client:
    """A client that does with a new tool list what its kind does."""

    def __init__(self, install: Install, info: dict):
        self.info, self.ids, self.tools, self.told = info, 0, {}, 0
        self.answers: dict[int, dict] = {}
        self.got = threading.Condition()
        self.err = install.repo.parent / f"err-{len(install.clients)}.txt"
        with self.err.open("w") as err:
            self.proc = subprocess.Popen(
                [sys.executable, "-P", "-m", "ddflow.mcpshim.shim", "--repo", str(install.repo)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True,
                env=install.env, cwd=install.repo,
            )  # fmt: skip
        install.clients.append(self)  # before anything can fail: `Install.close` ends it
        threading.Thread(target=self._read, daemon=True).start()
        self.ask("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo=info)
        self.send("notifications/initialized", notify=True)
        self.list()

    def _read(self):
        for line in self.proc.stdout:
            msg = json.loads(line)
            with self.got:
                if "id" in msg:
                    self.answers[msg["id"]] = msg
                elif msg["method"] == "notifications/tools/list_changed":
                    self.told += 1
                self.got.notify_all()

    def send(self, method, notify=False, **params) -> int:
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            self.ids += 1
            msg["id"] = self.ids
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        return self.ids

    def answer(self, rid, seconds=90) -> dict:
        with self.got:
            assert self.got.wait_for(lambda: rid in self.answers, seconds), self.err.read_text()
            return self.answers.pop(rid)

    def ask(self, method, **params) -> dict:
        got = self.answer(self.send(method, **params))
        assert "result" in got, got
        return got["result"]

    def list(self):
        new = {t["name"]: t for t in self.ask("tools/list")["tools"]}
        if self.info is KEEPS_FORMS:
            new = {n: self.tools.get(n, t) for n, t in new.items()}
        self.tools = new

    def call(self, name="ddflow_help", **params) -> dict:
        return self.ask("tools/call", name=name, arguments={}, **params)

    def hold(self, until: Path) -> int:
        """A call that lasts until ``until`` is there. It has reached its worker on return."""
        rid = self.send("tools/call", name="ddflow_help", arguments={}, hold=str(until))
        end = time.monotonic() + 60
        while not Path(f"{until}.held").exists():
            assert time.monotonic() < end, self.err.read_text()
            time.sleep(0.02)
        return rid

    def _children(self) -> list[int]:
        found = []
        for task in Path(f"/proc/{self.proc.pid}/task").glob("*/children"):  # any thread starts one
            try:
                found += [int(p) for p in task.read_text().split()]
            except (FileNotFoundError, ProcessLookupError):
                continue  # that thread has just ended: its children are another's now
        return sorted(found)

    def workers(self) -> list[int]:
        """The shim's processes: read until two looks agree, as threads end while they are read."""
        now, end = self._children(), time.monotonic() + 20
        while (again := self._children()) != now:
            assert time.monotonic() < end, f"its processes never settle: {self.err.read_text()}"
            now = again
        return now

    def settle(self, was: list[int], news: bool = True):
        """Work on until the new code serves, then do what this kind of client does when told.
        ``news``: whether there is anything to tell; if not, a while without a word is enough."""
        end = time.monotonic() + 60
        while set(self.workers()) & set(was) or not self.workers():
            assert time.monotonic() < end, self.err.read_text()
            self.call()
            time.sleep(0.05)
        if self.info is NEVER_LISTS:
            return
        with self.got:
            self.got.wait_for(lambda: self.told, 60 if news else 3)
        if self.told:
            self.list()

    def close(self) -> bool:
        """Whether the shim ended by itself once its client had left. It is ended either way."""
        if not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            self.proc.wait(60)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(30)
            return False
        return True


@pytest.fixture
def install(repo, tmp_path):
    installed_project(repo)
    run_cli(repo, "config", "mcp.shim_stale_check_every_s", "0", "--local")
    made = Install(tmp_path, repo)
    try:
        first = made.connect(NEVER_LISTS)  # its worker writes the settings the next shims read
        first.call()
        first.close()
        made.log.unlink()
        yield made
    finally:
        made.close()


def test_a_client_whose_handshake_fails_leaves_no_process(install, monkeypatch):
    def fails(self, *_args, **_kw):
        raise AssertionError("no answer")

    with monkeypatch.context() as m:
        m.setattr(Client, "ask", fails)
        with pytest.raises(AssertionError, match="no answer"):
            install.connect(LISTS_AGAIN)
    left = install.clients[-1].proc
    assert left.poll() is None, "its shim runs"
    install.close()
    assert left.poll() is not None


def forms(tools: dict) -> dict:
    return {n: sorted(t["inputSchema"].get("required", [])) for n, t in tools.items()}


def expected(client, new) -> str:
    """What the client's situation is, from its own list and that of a new connection alone."""
    have, want = forms(client.tools), forms(new.tools)
    if any(have[n] != want.get(n) for n in have):
        return "hard"  # it would call a tool that is gone, or without an argument it must give
    return "pending" if set(want) - set(have) else "current"


@pytest.mark.parametrize("info", [LISTS_AGAIN, KEEPS_FORMS, NEVER_LISTS], ids=lambda i: i["name"])
@pytest.mark.parametrize("change", [nothing_seen, tool_added, tool_removed, argument_demanded])
def test_the_upgrade_is_what_the_report_says_it_is(install, change, info):
    c = install.connect(info)
    c.call()
    was, shim = c.workers(), c.proc.pid
    change(install.pkg)
    c.settle(was, news=change is not nothing_seen)
    assert c.proc.pid == shim and c.proc.poll() is None, "the same connection"
    new = install.connect(info)
    row, truth = install.judgement(c), expected(c, new)
    said = "pending" if row.get("rung") == 3 else row["class"]
    assert said == truth, (row, sorted(set(new.tools) ^ set(c.tools)))
    assert install.judgement(new)["class"] == "current", "who connects now is up to date"
    assert bool(c.told) == (change is not nothing_seen and info is not NEVER_LISTS)
    if change is nothing_seen:
        assert truth == "current"
    elif info is NEVER_LISTS:
        assert truth == ("pending" if change is tool_added else "hard")
    elif info is KEEPS_FORMS and change is argument_demanded:
        assert truth == "hard"
    else:
        assert truth == "current"


def test_a_call_in_flight_ends_on_the_old_code_and_the_next_runs_on_the_new(install, tmp_path):
    c, go = install.connect(LISTS_AGAIN), tmp_path / "go"
    c.call()
    held = c.hold(go)
    was = c.workers()
    tool_added(install.pkg)
    c.call()
    assert install.helped() == ["old", "new"], "the call after the change ran on the new code"
    assert set(was) < set(c.workers()), "while the old worker still holds the first one"
    go.write_text("")
    assert "result" in c.answer(held)
    assert install.helped() == ["old", "new", "old"], "which it ends itself"
    c.settle(was)
    assert "ddflow_release" in c.tools


def test_a_worker_that_dies_costs_its_calls_only(install, tmp_path):
    c = install.connect(NEVER_LISTS)
    c.call()
    held = c.hold(tmp_path / "never")
    [worker] = c.workers()
    os.kill(worker, signal.SIGKILL)  # a process this test started
    got = c.answer(held)
    assert "outcome is unknown" in got["error"]["message"] and got["error"]["data"], got
    c.call()
    assert c.workers() != [worker] and c.proc.poll() is None
    assert install.judgement(c)["class"] == "current"


@pytest.mark.parametrize("mode", ["off", "auto"])
def test_a_changed_shim_restarts_itself_only_where_it_may(install, mode):
    run_cli(install.repo, "config", "mcp.shim_hard_restart", mode, "--local")
    # A shim reads its settings from the interface snapshot. Let this one be as old as it may be
    # ([mcp].init_snapshot_max_age_s): the next worker writes another, with the setting of now.
    (install.repo / ".ddflow" / "local" / "mcp-interface.json").unlink()
    first = install.connect(LISTS_AGAIN)
    first.call()
    first.close()
    c = install.connect(LISTS_AGAIN)
    c.call()
    assert c.ask("ping") == {}
    shim_changed(install.pkg)
    end = time.monotonic() + (60 if mode == "auto" else 6)
    while c.ask("ping") == {} and time.monotonic() < end:
        c.call()
        time.sleep(0.1)
    assert (c.ask("ping") != {}) == (mode == "auto"), c.err.read_text()
    c.call()
    row = install.judgement(c)
    assert row["class"] == ("current" if mode == "auto" else "hard"), row
    assert c.proc.poll() is None and row["pid"] == c.proc.pid, "the same process either way"
    assert mode == "off" or row["rung"] == 1, "what the client holds is still known"


def test_the_agent_reads_it_in_a_tool_result(install):
    """The words of the report reach the client whose agent must be restarted, once."""
    run_cli(install.repo, "config", "mcp.stale_check_every_s", "0", "--local")
    c = install.connect(NEVER_LISTS)
    c.call()
    was = c.workers()
    tool_removed(install.pkg)
    said, end = [], time.monotonic() + 60

    def work():
        texts = [t["text"] for t in c.call()["content"]]
        said.extend(t for t in texts if "ddflow_companions removed" in t)

    while not said or set(c.workers()) & set(was):
        assert time.monotonic() < end, c.err.read_text()
        work()
    for _ in range(3):
        work()
    assert len(said) == 1 and "restart the agent" in said[0], said


def across(calls: list[str]) -> bool:
    """Did a client work on both sides of the upgrade (`Install.helped`)? How often is its own."""
    return {"old", "new"} == set(calls) and calls == sorted(calls, reverse=True)


def test_the_call_log_tells_who_worked_across_the_upgrade(install):
    """What `test_a_real_agent_client` relies on: calls on one side only are not enough."""
    c = install.connect(LISTS_AGAIN)
    c.call()
    c.call()
    assert not across(install.helped()), "two calls, both before"
    tool_added(install.pkg)
    c.call()
    assert install.helped() == ["old", "old", "new"] and across(install.helped())
    c.call()
    assert across(install.helped()), "one more is no fault"
    install.log.unlink()
    assert not across(install.helped()), "none at all"
    c.call()
    c.call()
    assert not across(install.helped()), "both on the new code"


def test_processes_that_never_settle_end_the_wait(install, monkeypatch):
    c, clock = install.connect(NEVER_LISTS), iter(range(0, 10_000, 5))
    looks = iter(range(10_000))
    monkeypatch.setattr(c, "_children", lambda: [next(looks)])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    with pytest.raises(AssertionError, match="never settle"):
        c.workers()


@pytest.mark.skipif(not REAL, reason="off: MCP_E2E_REAL_CLIENT names no client (see above)")
def test_a_real_agent_client(install, tmp_path):
    """One short run of an installed agent CLI: it must call a tool of this copy before
    and after an upgrade. Its prompt is fixed and names nothing of any project."""
    if REAL != "claude":
        pytest.skip(f"no recipe for {REAL!r}")
    if not (cli := shutil.which(REAL)):
        pytest.skip(f"{REAL} is not installed")
    keep = ("PYTHONPATH",)
    server = {"command": sys.executable, "args": ["-P", "-m", "ddflow.mcpshim.shim", "--repo",
              str(install.repo)], "env": {k: install.env[k] for k in keep}}  # fmt: skip
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"ddflow": server}}))
    done = threading.Event()

    def upgrade():
        while not install.helped():
            if done.wait(0.05):
                return  # the client ended without a call
        tool_added(install.pkg)

    threading.Thread(target=upgrade, daemon=True).start()
    prompt = (
        "Call the MCP tool ddflow_help. Then call ddflow_help again. Then list the names of all "
        "tools of the ddflow server that you have now. Reply with those names only."
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("DDFLOW_")}
    try:
        out = subprocess.run(
            [cli, "-p", "--strict-mcp-config", "--mcp-config", str(config), "--allowedTools",
             "mcp__ddflow", "--model", "haiku", prompt],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300,
        )  # fmt: skip
    finally:
        done.set()
    assert out.returncode == 0, out.stderr[-800:]
    assert across(install.helped()), f"calls before the upgrade and after it: {install.helped()}"
    assert "ddflow_release" in out.stdout, "it saw the tool that came with the upgrade"
