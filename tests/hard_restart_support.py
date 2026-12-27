"""What the hard-restart tests share (SU-hard-restart): a shim of their own and a scripted client.

Every test starts its OWN shim: a copy of the `ddflow.mcpshim` package in a temp directory, with a
fixture worker and a temp project. Nothing here looks for, signals or restarts a server it did not
start. Loaded as a plugin for its fixtures.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from ddflow.mcpshim import restart as RS
from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import snapshot as S
from ddflow.mcpshim import stale as ST

ROOT = Path(__file__).resolve().parents[1]


WORKER = ROOT / "tests" / "fixtures" / "mcp_shim" / "restart_worker.py"


OLD_PING = '{"jsonrpc": "2.0", "id": cid, "result": {}}'


NEW_PING = '{"jsonrpc": "2.0", "id": cid, "result": {"new": True}}'


LIMITS = {"stale_check_every_s": 0, "hello_timeout_s": 20.0, "drain_timeout_s": 10.0}


INIT = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "scripted"}}


ENTRY = "import sys\nfrom ddflow.mcpshim.shim import main\nsys.exit(main())\n"


#: The two heads installers give a console script; the second when the path is long or has a space.
HEADS = {
    "shebang": f"#!{sys.executable}\n",
    "sh": f"#!/bin/sh\n'''exec' \"{sys.executable}\" \"$0\" \"$@\"\n' '''\n",
}


class Client:
    """A scripted MCP client over the pipes of a shim process it started itself."""

    def __init__(self, tmp_path: Path, mode: int, env=None, edit=None, script="", **limits):
        self.pkg = tmp_path / "pkg" / "ddflow"
        shutil.copytree(
            ROOT / "ddflow" / "mcpshim",
            self.pkg / "mcpshim",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shutil.copy(ROOT / "ddflow" / "__init__.py", self.pkg)
        if edit:
            self.new_code(*edit)
        (self.pkg / "surfaces").mkdir()
        (self.pkg / "surfaces" / "__init__.py").write_text("")
        shutil.copy(WORKER, self.pkg / "surfaces" / "worker.py")
        self.repo = tmp_path / "proj"
        (self.repo / ".ddflow" / "local").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.snapshot({**LIMITS, "hard_restart": mode, **limits})
        self.digest = tmp_path / "digest"
        self.digest.write_text("d" * 64)
        self.err = tmp_path / "stderr"
        env = {k: v for k, v in os.environ.items() if not k.startswith("DDFLOW")} | (env or {})
        env.update(PYTHONPATH=str(tmp_path / "pkg"), DIGEST_FILE=str(self.digest))
        launch = [sys.executable, "-m", "ddflow.mcpshim.shim", "--repo", str(self.repo)]
        if script:  # as an installer writes `ddflow-mcp`; no argument: the project is the cwd
            path = tmp_path / "ddflow-mcp"
            path.write_text(script + ENTRY)
            path.chmod(0o755)
            launch = [str(path)]
        with self.err.open("w") as err:
            self.proc = subprocess.Popen(
                launch,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=err,
                env=env,
                cwd=self.repo if script else tmp_path,
            )
        self.replies: queue.Queue = queue.Queue()
        self.ids = 0
        threading.Thread(target=self._pump, daemon=True).start()

    def snapshot(self, limits):
        """Only the limits matter: another version's snapshot serves no reply."""
        data = {"form": S.FORM, "version": "0", "digest": "x", "tier": "lean", "limits": limits}
        data |= {"protocols": ["2025-11-25"], "modern_protocols": [], "capabilities": {}}
        data |= {"server_info": {"name": "d"}, "instructions": "", "tools": [], "prompts": []}
        assert S.problems(data) == []
        S.path(self.repo).write_text(S.dumps(data))

    def _pump(self):
        for line in self.proc.stdout:
            self.replies.put(json.loads(line))
        self.replies.put(None)

    def raw(self, data: bytes):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def send(self, method, **params) -> int:
        self.ids += 1
        msg = {"jsonrpc": "2.0", "id": self.ids, "method": method, "params": params}
        self.raw(json.dumps(msg).encode() + b"\n")
        return self.ids

    def recv(self, timeout=40):
        item = self.replies.get(timeout=timeout)
        assert item is not None, f"the connection was closed: {self.err.read_text()}"
        return item

    def call(self, method="tools/call", **params):
        rid = self.send(method, **params)
        reply = self.recv()
        assert reply.get("id") == rid, reply
        return reply["result"]

    def asks(self):
        """What `ddflow upgrade --apply` leaves for the shims. The next call sees it."""
        ST.ask(self.repo, {ST.stamp(ST.own_scan(self.pkg))})

    def new_code(self, old=OLD_PING, new=NEW_PING, file="shim.py"):
        path = self.pkg / "mcpshim" / file
        text = path.read_text()
        assert old in text
        path.write_text(text.replace(old, new))

    def said(self, text, count=1, timeout=40):
        """Wait until the shim's log says `text`."""
        end = time.monotonic() + timeout
        while self.err.read_text().count(text) < count:
            assert time.monotonic() < end, f"never said {text!r}: {self.err.read_text()}"
            assert self.proc.poll() is None, self.err.read_text()
            time.sleep(0.05)

    def record(self):
        path = self.repo / ".ddflow" / "local" / "mcp-servers" / f"{self.proc.pid}.json"
        return json.loads(path.read_text())

    def close(self):
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            return self.proc.wait(30)
        except subprocess.TimeoutExpired:  # our own child, never another process
            self.proc.kill()
            raise


@pytest.fixture
def client(tmp_path):
    made = []

    def make(mode=RS.AUTO, env=None, edit=None, script="", **limits):
        made.append(Client(tmp_path, mode, env, edit, script, **limits))
        return made[-1]

    yield make
    for c in made:
        c.close()


DONE = "the shim is replaced by its new code"


#: A restart that was going to happen has happened by then: the files are quiet, the check is done.
LONG_ENOUGH = ST.SETTLE_NS / 1e9 + 1.5


KEPT = "restart your agent"


def draining(client, tmp_path, mode=RS.ON_UPGRADE):
    """A client whose shim is in the middle of its replacement: its worker drains until let go."""
    go = tmp_path / "drained"
    c = client(mode, {"DRAIN_HOLD": str(go)}, stale_swap=0)
    c.call()
    c.new_code()
    c.asks()
    c.call()
    end = time.monotonic() + 40
    while not Path(f"{go}.draining").exists():
        assert time.monotonic() < end, c.err.read_text()
        time.sleep(0.02)
    return c, go


def gone(pid, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def pipe():
    r, w = os.pipe()
    yield r, w
    for fd in (r, w):
        try:
            os.close(fd)
        except OSError:
            pass


def new_shim(tmp_path, **limits):
    return SH.Shim(
        tmp_path, ["none"], limits={"hard_restart": RS.AUTO, **limits}, src_root=tmp_path
    )


GOOD = 'import json,os,sys; s=json.loads(os.environ["DDFLOW_MCP_SHIM_STATE"]); s.pop("trial"); '


SAY = 'print(json.dumps({"id": 1, "result": {"root": R, "own": O, "state": s}}))'


def a_worker(digest):
    return type("W", (), {"digest": digest})()


@pytest.fixture
def quiet_files(monkeypatch):
    """The test's directory was made just now: without this a restart would wait two seconds."""
    monkeypatch.setattr(ST, "own_settled", lambda _root: True)


@pytest.fixture
def asked(monkeypatch):
    """How often the client was to be told of a changed tool list."""
    out = []
    monkeypatch.setattr(RS.AN.Announcer, "request", lambda self: out.append(1))
    monkeypatch.setattr(RS.AN.Announcer, "capability", lambda self: "honours")
    return out
