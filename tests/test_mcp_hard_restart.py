"""SU-hard-restart: the shim replaces itself with its new code under a live stdio connection.

Every test starts its OWN shim: a copy of the `ddflow.mcpshim` package in a temp directory, with a
fixture worker and a temp project, driven by a scripted client. Nothing here looks for, signals or
restarts a server it did not start.
"""

from __future__ import annotations

import io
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
from ddflow.mcpshim import swap as SW
from ddflow.mcpshim.lineio import LineInput

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "tests" / "fixtures" / "mcp_shim" / "restart_worker.py"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="a process is replaced in place")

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


def test_the_shim_replaces_itself_and_the_connection_goes_on(client):
    c = client()
    c.call("initialize", **INIT)
    before = c.call()
    assert c.call("ping") == {}
    c.new_code()
    c.call()  # the look before a forwarded call finds the change
    c.said(DONE)
    assert KEPT not in c.err.read_text(), "nobody is told to do what the shim does itself"
    assert c.call("ping") == {"new": True}, "the new code answers on the same connection"
    after = c.call()
    assert before["shim"] == after["shim"] == c.proc.pid, "the shim is the same process"
    assert after["pid"] != before["pid"], "its worker is a new one"
    assert after["conn"] == before["conn"], "protocol, client and connection id are carried over"
    assert after["conn"]["protocol"] == "2025-11-25"
    assert after["conn"]["client_info"] == {"name": "scripted"}
    assert after["leak"] is False, "the handed-on state is not left in the environment"
    c.new_code(NEW_PING, OLD_PING)
    c.call()
    c.said(DONE, 2)
    assert c.call("ping") == {}, "and again"
    assert c.close() == 0


@pytest.mark.parametrize("head", HEADS)
def test_a_shim_started_by_its_installed_script_restarts_too(client, head):
    if head == "shebang" and len(sys.executable) > 120:
        pytest.skip("the kernel cuts a longer shebang")
    c = client(script=HEADS[head])
    before = c.call()
    for turn, (ping, answer) in enumerate(
        (((OLD_PING, NEW_PING), {"new": True}), ((NEW_PING, OLD_PING), {}))
    ):
        c.new_code(*ping)
        c.call()
        c.said(DONE, turn + 1)
        assert c.call("ping") == answer
    after = c.call()
    assert after["conn"] == before["conn"] and after["conn"]["called_from"] == str(c.repo)


def test_no_request_is_lost_or_answered_twice_across_restarts(client):
    c = client(restart_max=20)
    c.call("initialize", **INIT)
    c.call()
    sent, ping = [], [OLD_PING, NEW_PING]
    for turn in range(3):
        time.sleep(0.5)  # a change during a start is another test's
        c.new_code(*ping)
        ping.reverse()
        end = time.monotonic() + 40
        while c.err.read_text().count(DONE) <= turn and time.monotonic() < end:
            sent += [c.send("ping"), c.send("tools/call"), c.send("ping")]
            time.sleep(0.15)
        assert c.err.read_text().count(DONE) == turn + 1, "a busy client put the restart off"
        sent += [c.send("tools/call") for _ in range(5)]
    got = [c.recv() for _ in sent]
    assert sorted(r["id"] for r in got) == sent
    assert all("result" in r for r in got), [r for r in got if "error" in r]
    c.close()
    assert c.replies.get(timeout=10) is None, "something was answered twice"


def test_a_change_that_lands_while_the_new_shim_starts_is_not_missed(client):
    """It may import the old code and look at the files after the change: then it would take the
    new files for what it runs, and never notice."""
    c = client(restart_max=20)
    c.call()
    ping = [OLD_PING, NEW_PING]
    for delay in (0.0, 0.03, 0.05, 0.07, 0.1):
        n = c.err.read_text().count(DONE)
        c.new_code(*ping)
        c.call()
        c.said(DONE, n + 1)
        ping.reverse()
        time.sleep(delay)
        c.new_code(*ping)  # back again, while the new shim starts
        ping.reverse()
        end = time.monotonic() + 15
        want = {} if ping[0] == OLD_PING else {"new": True}
        while c.call() and c.call("ping") != want:
            assert time.monotonic() < end, f"runs old code unnoticed (change after {delay} s)"
            time.sleep(0.2)


@pytest.mark.parametrize(
    ("file", "line"),
    [
        ("announce.py", "import secrets\n"),
        ("limits.py", "import math\n"),
        ("snapshot.py", "import copy\n"),
    ],
)
def test_a_change_during_the_import_of_the_shim_is_not_missed(client, file, line):
    """A module that rewrites another file as it is imported puts the change in that very moment."""
    late = (
        "from pathlib import Path as _P\n_F = _P(__file__).with_name('notice.py')\n"
        "if 'LATE' not in _F.read_text():\n"
        "    _F.write_text(_F.read_text() + '\\nLATE = 1\\n')\n"
    )
    c = client(edit=(line, line + late, file))
    c.call()
    c.said(DONE)


@pytest.mark.parametrize("target", ["../__init__.py", "__init__.py", "wire.py", "stale.py"])
def test_a_change_of_what_is_imported_before_the_scan_is_not_missed(client, target):
    """`stale` rewrites a file that this process has already read when the scan comes to it."""
    late = (
        f"_F = Path(__file__).parent / {target!r}\n"
        "if '\\nLATE' not in _F.read_text():\n"
        "    _F.write_text(_F.read_text() + '\\nLATE = 1\\n')\n"
    )
    c = client(edit=("from .wire import log\n", "from .wire import log\n\n" + late, "stale.py"))
    c.call()
    c.said(DONE)


def test_what_is_imported_before_the_files_are_noted_is_as_little_as_can_be():
    code = (
        "import sys, ddflow.mcpshim as m; "
        "print(*[n for n in sys.modules if n.startswith(m.__name__ + '.')])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, check=True
    )
    names = [n.removeprefix("ddflow.mcpshim.") for n in out.stdout.split()]
    assert names[0] == "early", "before anything else of the package"
    assert set(names) == {"early", "stale", "wire"}


def test_a_change_before_the_first_worker_starts_is_not_missed(client):
    """That worker starts on the new files, so to it nothing ever changed."""
    c = client()
    assert c.call("ping") == {}, "the shim runs, and has no worker yet"
    c.new_code()
    c.call()
    c.said(DONE)
    assert c.call("ping") == {"new": True}


def test_a_half_written_request_survives(client):
    c = client()
    c.call()
    line = json.dumps({"jsonrpc": "2.0", "id": "h", "method": "ping"}).encode() + b"\n"
    c.new_code()
    c.send("tools/call")
    c.raw(line[:20])
    assert "pid" in c.recv()["result"]
    time.sleep(LONG_ENOUGH)
    c.raw(line[20:])
    assert c.recv()["id"] == "h"
    c.said(DONE)
    assert c.call("ping") == {"new": True}


def test_the_rest_of_an_oversized_request_is_never_taken_for_a_request(client):
    """Its first part was read and refused; a restart now would make the new shim read the rest."""
    c = client(max_line_bytes=2048)
    c.call()
    c.new_code()
    c.send("tools/call")
    c.raw(b"x" * 2049)  # as much as is read at once, and nothing is left in hand
    got = [c.recv(), c.recv()]
    assert sorted("error" in r for r in got) == [False, True]
    time.sleep(LONG_ENOUGH)
    assert DONE not in c.err.read_text(), "in the middle of a line"
    c.raw(b'{"jsonrpc": "2.0", "id": "evil", "method": "tools/call"}\n')
    c.said(DONE)
    assert c.call("ping") == {"new": True}, "and the rest was thrown away with its line"


def test_a_running_call_is_finished_first(client, tmp_path):
    c = client()
    c.call()
    go = tmp_path / "go"
    held = c.send("tools/call", hold=str(go))
    c.new_code()
    assert "pid" in c.call(), "the worker is swapped, the old one still serves"
    time.sleep(LONG_ENOUGH)
    assert DONE not in c.err.read_text()
    assert c.call("ping") == {}
    go.write_text("")
    assert c.recv()["id"] == held
    c.said(DONE)
    assert c.call("ping") == {"new": True}


def test_a_call_on_the_current_worker_is_finished_first(client, tmp_path):
    """No worker was replaced here, so nothing but the running call holds the restart back."""
    c = client(RS.ON_UPGRADE, stale_swap=0)
    c.call()
    c.new_code()
    go = tmp_path / "go"
    held = c.send("tools/call", hold=str(go), note=RS.METHOD)
    time.sleep(LONG_ENOUGH)
    ping = c.send("ping")
    assert c.recv(timeout=5)["id"] == ping, "the shim must not stand still while it waits"
    assert DONE not in c.err.read_text()
    go.write_text("")
    assert "pid" in c.recv()["result"], held
    c.said(DONE)


def _draining(client, tmp_path):
    """A client whose shim is in the middle of its replacement: its worker drains until let go."""
    go = tmp_path / "drained"
    c = client(RS.ON_UPGRADE, {"DRAIN_HOLD": str(go)}, stale_swap=0)
    c.call()
    c.new_code()
    c.call(note=RS.METHOD)
    end = time.monotonic() + 40
    while not Path(f"{go}.draining").exists():
        assert time.monotonic() < end, c.err.read_text()
        time.sleep(0.02)
    return c, go


def test_requests_that_wait_in_the_pipe_during_the_replacement_are_answered(client, tmp_path):
    c, go = _draining(client, tmp_path)
    ids = [c.send("ping"), c.send("tools/call"), c.send("ping")]
    c.raw(b'{"jsonrpc": "2.0", "id": "half", ')
    time.sleep(0.3)
    assert c.replies.empty() and DONE not in c.err.read_text(), "they do wait"
    go.write_text("")
    c.said(DONE)
    c.raw(b'"method": "ping"}\n')
    got = {r["id"]: r["result"] for r in (c.recv() for _ in range(4))}
    assert got.keys() == {*ids, "half"}
    assert got[ids[0]] == got["half"] == {"new": True}, "answered by the new shim"


def test_the_restart_waits_until_the_code_is_quiet(client):
    """A merge writes many files: a shim that restarts in the middle imports half of it."""
    c = client()
    c.call()
    ping = [OLD_PING, NEW_PING]
    end = time.monotonic() + 1.5 * ST.SETTLE_NS / 1e9
    while time.monotonic() < end:  # it is written again and again, longer than the settling takes
        c.new_code(*ping)
        ping.reverse()
        c.call()
        time.sleep(0.2)
    c.new_code("import json\n", "import json\n\n")
    last = time.monotonic()
    assert DONE not in c.err.read_text()
    c.call()
    c.said(DONE)
    assert time.monotonic() - last > 0.8 * ST.SETTLE_NS / 1e9


def test_files_written_during_the_replacement_are_waited_for(client, tmp_path):
    """The same content again: nothing changed, but somebody is writing, and more may follow."""
    c, go = _draining(client, tmp_path)
    path = c.pkg / "mcpshim" / "wire.py"
    path.write_bytes(path.read_bytes())
    written = time.monotonic()
    go.write_text("")
    c.said(DONE)
    assert time.monotonic() - written > 0.8 * ST.SETTLE_NS / 1e9
    assert c.call("ping") == {"new": True}


def test_code_that_changed_after_its_check_is_not_started(client, tmp_path):
    c, go = _draining(client, tmp_path)
    c.new_code("import json\n", "import json\n)\n")  # broken, after the check passed
    go.write_text("")
    c.said("the old shim keeps serving")
    assert DONE not in c.err.read_text()
    assert c.call("ping") == {}, "the old shim serves on"
    c.new_code("import json\n)\n", "import json\n")
    assert "SyntaxError" in c.err.read_text()


@pytest.mark.parametrize(
    ("old", "new", "file", "why"),
    [
        ("import json\n", "import json\nimport no_such_module\n", "shim.py", "ModuleNotFoundError"),
        ("import json\n", "import json\n)\n", "shim.py", "SyntaxError"),
        ("FORM = 1\n", "FORM = 2\n", "restart.py", "did not take over"),
        ("if not (self.trial and", "if not (False and", "restart.py", "did not"),
    ],
    ids=["import-error", "syntax-error", "other-state-form", "no-check"],
)
def test_a_new_shim_that_fails_its_check_is_never_started(client, old, new, file, why):
    c = client(restart_max=2, stale_swap=1)
    worker = c.call()["pid"]
    c.new_code(old, new, file)
    c.send("tools/call")  # (its worker imports the shim package too: it may be refused)
    c.recv()
    c.said(KEPT + "\n", 1)
    assert DONE not in c.err.read_text()
    assert c.call("ping") == {}, "the old shim keeps serving"
    assert why in c.record()["refused"]
    time.sleep(LONG_ENOUGH)
    assert c.err.read_text().count("hard restart: the new shim") <= 2, "the tries are bounded"
    assert worker


def test_off_leaves_the_reading_and_the_shim_alone(client):
    c = client(RS.OFF)
    c.call()
    c.new_code()
    c.call()
    c.said("the shim's own code changed")
    time.sleep(LONG_ENOUGH)
    assert c.call("ping") == {}
    assert DONE not in c.err.read_text()
    c.call(note=RS.METHOD)
    c.said("hard restart is off")
    assert SH.DEFAULTS["hard_restart"] == RS.OFF


def test_on_upgrade_restarts_only_when_asked(client):
    c = client(RS.ON_UPGRADE)
    c.call()
    c.new_code()
    c.call()
    time.sleep(LONG_ENOUGH)
    assert c.call("ping") == {}, "a change alone restarts nothing"
    c.call(note=RS.METHOD)
    c.said(DONE)
    assert c.call("ping") == {"new": True}


def test_auto_works_with_the_worker_swap_off(client):
    """`[mcp].on_upgrade = off` stops the worker swap, not the shim's own restart."""
    c = client(stale_swap=0)
    worker = c.call()["pid"]
    assert c.call()["pid"] == worker
    c.new_code()
    assert c.call()["pid"] == worker, "the worker is not swapped"
    c.said(DONE)
    assert c.call("ping") == {"new": True}


def test_asking_with_nothing_new_changes_nothing(client):
    c = client(RS.ON_UPGRADE)
    pid = c.call()["pid"]
    c.call(note=RS.METHOD)
    time.sleep(LONG_ENOUGH)
    assert c.call()["pid"] == pid
    assert "hard restart" not in c.err.read_text()


def test_restarts_are_bounded(client):
    c = client(restart_max=1, restart_window_s=3600.0)
    c.call()
    c.new_code()
    c.call()
    c.said(DONE)
    c.call()
    c.new_code(NEW_PING, OLD_PING)
    c.call()
    c.said("too often")
    assert c.call("ping") == {"new": True}


def test_a_changed_tool_list_is_announced_after_the_restart(client):
    c = client()
    c.call("initialize", **INIT)
    c.call()
    c.digest.write_text("e" * 64)
    (c.pkg / "surfaces" / "other.py").write_text("")  # swapped and announced as ever
    c.call()
    assert {c.recv()["method"], c.recv()["method"]} == {
        "notifications/tools/list_changed",
        "notifications/prompts/list_changed",
    }
    c.call("tools/list")  # the client took notice: no observation is open
    c.new_code()
    c.call()
    c.digest.write_text("f" * 64)  # what the worker of the new shim will say
    c.said(DONE)
    assert c.recv()["method"] == "notifications/tools/list_changed"


def test_a_swap_tells_the_client_once_however_long_the_old_worker_takes(client, tmp_path):
    go = tmp_path / "drained"
    c = client(RS.OFF, {"DRAIN_HOLD": str(go)})
    c.call("initialize", **INIT)
    c.call()
    c.digest.write_text("e" * 64)
    (c.pkg / "surfaces" / "other.py").write_text("")
    c.call()
    time.sleep(1.0)  # far longer than notifications are held back to be sent as one
    assert c.replies.empty(), "told before the swap is done, and then told again"
    go.write_text("")
    assert c.recv()["method"] == "notifications/tools/list_changed"
    assert c.recv()["method"] == "notifications/prompts/list_changed"
    time.sleep(1.0)
    assert c.replies.empty()


def test_a_listen_stream_goes_on_after_the_restart(client):
    c = client()
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    want = {"toolsListChanged": True}
    listen = c.send("subscriptions/listen", _meta=meta, notifications=want)
    assert c.recv()["method"] == "notifications/subscriptions/acknowledged"
    c.call(_meta=meta)
    c.new_code()
    c.call(_meta=meta)
    c.digest.write_text("f" * 64)
    c.said(DONE)
    note = c.recv()
    assert note["method"] == "notifications/tools/list_changed"
    assert note["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"] == listen


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc")
def test_restarts_leave_no_process_and_no_descriptor_behind(client):
    c = client(restart_max=20)
    proc = Path("/proc") / str(c.proc.pid)
    counts, ping = [], [OLD_PING, NEW_PING]
    for turn in range(3):
        c.call()
        c.new_code(*ping)
        ping.reverse()
        c.call()
        c.said(DONE, turn + 1)
        worker = c.call()["pid"]
        children = (proc / "task" / str(c.proc.pid) / "children").read_text().split()
        assert children == [str(worker)], "an old worker or a try was left behind"
        counts.append(len(list((proc / "fd").iterdir())))
    assert len(set(counts)) == 1, counts


def test_a_client_that_leaves_while_a_restart_waits_ends_the_shim(client, tmp_path):
    c = client(drain_timeout_s=1.0)
    c.call()
    c.send("tools/call", hold=str(tmp_path / "never"))
    c.new_code()
    c.call()
    c.said("the shim's own code changed")
    assert c.close() == 0
    assert DONE not in c.err.read_text()


def _gone(pid, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_a_client_that_leaves_during_the_check_leaves_no_process_behind(client, tmp_path):
    """The new shim hangs in its check, and nobody is left to end it when the time is up."""
    c = client()
    c.call()
    pid = tmp_path / "pid"
    hang = (
        "import json\nimport os as _o\nimport time as _t\n"
        f"if '{RS.STATE_ENV}' in _o.environ:\n"
        f"    open({str(pid)!r}, 'w').write(str(_o.getpid()))\n"
        "    _t.sleep(300)\n"
    )
    c.new_code("import json\n", hang)
    c.call()
    end = time.monotonic() + 30
    while not (pid.exists() and pid.read_text()):
        assert time.monotonic() < end, c.err.read_text()
        time.sleep(0.05)
    assert c.close() == 0
    assert _gone(int(pid.read_text()))


def test_a_client_that_sends_and_leaves_at_once_is_still_answered(client):
    """The end of the input and the last requests cross the exec in the pipe."""
    c = client()
    c.call()
    c.new_code()
    c.call()
    ids = [c.send("ping"), c.send("tools/call")]
    assert c.close() == 0
    got = []
    while (item := c.replies.get(timeout=20)) is not None:
        got.append(item["id"])
    assert sorted(got) == ids


# ---- the parts ----------------------------------------------------------------------------------


@pytest.fixture
def pipe():
    r, w = os.pipe()
    yield r, w
    for fd in (r, w):
        try:
            os.close(fd)
        except OSError:
            pass


def test_the_line_input_reads_what_a_text_stream_would(pipe):
    r, w = pipe
    text = "a\nbbé\r\n\nlast"
    os.write(w, text.encode())
    os.close(w)
    lines = LineInput(r)
    assert [lines.readline(100) for _ in range(5)] == ["a\n", "bbé\r\n", "\n", "last", ""]


def test_the_line_input_cuts_at_the_limit_in_bytes(pipe):
    r, w = pipe
    os.write(w, b"x" * 10 + b"\nok\n")
    lines = LineInput(r)
    assert [lines.readline(4) for _ in range(4)] == ["xxxx", "xxxx", "xx\n", "ok\n"]


def test_idle_is_called_only_with_nothing_in_hand_and_a_wake_calls_it_again(pipe):
    r, w = pipe
    seen = []
    lines = LineInput(r, lambda: seen.append(bytes(lines.buf)))
    os.write(w, b"a\nb\npart")
    assert [lines.readline(100), lines.readline(100)] == ["a\n", "b\n"]
    assert seen == [b""], "not between two lines that were read together"
    got = []
    t = threading.Thread(target=lambda: got.append(lines.readline(100)))
    t.start()
    lines.wake()
    os.write(w, b"ial\n")
    t.join(10)
    assert got == ["partial\n"] and seen == [b""], "never with half a line in hand"
    t = threading.Thread(target=lambda: got.append(lines.readline(100)))
    t.start()
    end = time.monotonic() + 10
    while len(seen) < 2 and time.monotonic() < end:
        time.sleep(0.01)
    lines.wake()
    while len(seen) < 3 and time.monotonic() < end:
        time.sleep(0.01)
    os.write(w, b"x\n")
    t.join(10)
    assert len(seen) == 3 and got[-1] == "x\n"


def test_idle_is_not_called_in_the_middle_of_a_line_that_was_cut(pipe):
    r, w = pipe
    seen = []
    lines = LineInput(r, lambda: seen.append(1))
    os.write(w, b"xxxx")
    assert lines.readline(4) == "xxxx" and seen == [1]
    os.write(w, b"yy\n")
    assert lines.readline(100) == "yy\n" and seen == [1], "the line had not ended"
    os.write(w, b"next\n")
    assert lines.readline(100) == "next\n" and seen == [1, 1]


def _shim(tmp_path, **limits):
    return SH.Shim(
        tmp_path, ["none"], limits={"hard_restart": RS.AUTO, **limits}, src_root=tmp_path
    )


def test_a_system_without_exec_in_place_refuses_and_reads_as_before(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(RS, "in_place", lambda: False)
    shim = _shim(tmp_path)
    assert RS.start(shim, None, sys.stdin, sys.stdout) is sys.stdin
    shim.restart.request()
    err = capfd.readouterr().err
    assert "cannot replace a process in place" in err and KEPT in err


@pytest.mark.parametrize("data", [{}, {"form": 1}, {"form": 2}, {"form": 1, "announce": []}])
def test_a_state_it_does_not_know_is_not_taken_over(tmp_path, data):
    shim = _shim(tmp_path)
    was = shim.connection
    with pytest.raises(ValueError):
        shim.restart.adopt(data)
    assert shim.connection == was


def test_the_state_leaves_the_environment_and_garbage_is_no_state():
    env = {RS.STATE_ENV: '{"form":1}', "A": "b"}
    assert RS.take(env) == {"form": 1} and env == {"A": "b"}
    assert RS.take(env) is None
    assert RS.take({RS.STATE_ENV: "nonsense"}) == {}


def test_a_failed_exec_leaves_the_old_shim_serving(tmp_path, monkeypatch, capfd):
    shim = _shim(tmp_path)
    shim.out = sys.stdout
    r = shim.restart

    def fail(*_a):
        raise OSError("no")

    monkeypatch.setattr(RS.os, "execve", fail)
    now = ST.stamp(ST.own_scan(tmp_path))
    r.wanted, r.proved = True, now
    r.replace(now)
    assert not r.wanted and "OSError" in r.refused
    assert shim.spawn_lock.acquire(blocking=False), "nothing is left locked"
    assert KEPT in capfd.readouterr().err


@pytest.mark.parametrize("what", ["call", "answer", "old worker", "swap", "quiet", "cap", "wait"])
def test_each_thing_a_restart_would_lose_holds_it_back(tmp_path, what):
    shim = _shim(tmp_path)
    r, a = shim.restart, RS.AN.of(shim)
    assert r.busy() == ""
    if what == "call":
        shim.pending[1] = (1, False, "tools/call", None)  # a cancelled one counts too
    elif what == "answer":
        shim._awaiting_client_replies[1] = {1}
    elif what == "old worker":
        shim.retiring.append(object())
    elif what == "swap":
        vars(shim)["swapping"] = True
    else:
        setattr(a, what, threading.Timer(60, print))
    assert r.busy()


def test_what_opens_while_the_worker_drains_puts_the_restart_off(tmp_path, monkeypatch):
    shim = _shim(tmp_path)
    r, started = shim.restart, []
    monkeypatch.setattr(RS.os, "execve", lambda *a: started.append(a))

    class Old:
        digest = "d"

    def retire(s, old):
        s.retiring.remove(old)
        RS.AN.of(s).wait = threading.Timer(60, print)

    monkeypatch.setattr(RS.RT, "retire", retire)
    shim.worker = Old()
    r.wanted = True
    r.replace(ST.stamp(ST.own_scan(tmp_path)))
    assert started == [] and r.wanted, "it is still wanted, and looked at again"


GOOD = 'import json,os,sys; s=json.loads(os.environ["DDFLOW_MCP_SHIM_STATE"]); s.pop("trial"); '
SAY = 'print(json.dumps({"id": 1, "result": {"root": R, "own": O, "state": s}}))'


@pytest.mark.parametrize(
    ("code", "why"),
    [
        (GOOD + "R, O = sys.argv[1:]; " + SAY, ""),
        (GOOD + "R, O = 'elsewhere', sys.argv[2]; " + SAY, "another copy"),
        (GOOD + "R, O = sys.argv[1], 'other'; " + SAY, "other code"),
        (GOOD + "R, O = sys.argv[1:]; s['protocol'] = 'x'; " + SAY, "did not take over"),
        (GOOD + "R, O = sys.argv[1:]; " + SAY + "; " + SAY, "did not answer its check"),
        ("print('hello')", "did not answer its check"),
        ("pass", "did not answer its check"),
        ("import time; time.sleep(30)", "in time"),
        ("raise SystemExit(3)", "stopped with 3"),
    ],
)
def test_the_new_shim_must_prove_what_it_is(tmp_path, code, why):
    shim = _shim(tmp_path, hello_timeout_s=3.0)
    now = ST.stamp(ST.own_scan(tmp_path))
    shim.restart.launch = [sys.executable, "-c", code, str(tmp_path), now]
    said = shim.restart._try(now)
    assert (said == "") if why == "" else (why in said), said


def test_a_state_too_large_for_the_environment_is_not_handed_over(tmp_path):
    shim = _shim(tmp_path)
    RS.AN.of(shim).subs["x" * RS.MAX_STATE_BYTES] = {"tools": True, "prompts": False}
    shim.restart.launch = ["/nonexistent"]
    assert "too large" in shim.restart._try("")


def test_a_whole_state_of_another_form_is_not_taken_over(tmp_path):
    state = _shim(tmp_path).restart.state()
    _shim(tmp_path).restart.adopt(state)
    with pytest.raises(ValueError):
        _shim(tmp_path).restart.adopt({**state, "form": 2})


def test_only_a_shim_on_trial_answers_the_check(client):
    c = client(RS.OFF)
    assert "pid" in c.call(RS.CHECK), "an ordinary client's request goes to the worker"


def test_a_try_that_dies_still_counts(tmp_path, monkeypatch):
    """Its thread is gone and nothing was proved: without a count it would be tried for ever."""
    shim = _shim(tmp_path, restart_max=2)
    r, tries = shim.restart, []
    monkeypatch.setattr(r, "try_new", tries.append)
    monkeypatch.setattr(ST, "own_scan", lambda _root: {"new": (1, 1)})
    r.wanted = True
    for _ in range(20):
        if r.idle() is None:
            break
        r.trying and r.trying.join(5)
    assert len(tries) == 2 and not r.wanted


def test_a_new_shim_that_hangs_is_ended(tmp_path):
    from ddflow.mcpshim.child import ask_once

    pid = tmp_path / "pid"
    code = f"import os,time; open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    seen = []
    assert ask_once([sys.executable, "-c", code], "", dict(os.environ), 3.0, seen.append) is None
    assert seen[0].poll() is not None
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def test_a_swap_that_is_not_announced_yet_holds_the_restart_back(tmp_path, monkeypatch):
    """The old worker is gone and the client was not told of the new tools: a restart now would
    hand on the new digest as if it had been."""
    shim = _shim(tmp_path)
    seen = []

    class New:
        proc = type("P", (), {"pid": 1})()
        digest, dead = "new", False

    old = New()
    monkeypatch.setattr(SW, "_switch", lambda *_a: (old, {"ok": True, "digest_changed": True}))
    monkeypatch.setattr(SW.RT, "retire", lambda *_a: "drained")
    real = SW.AN.Announcer.on_swap

    def on_swap(self, result):
        seen.append(shim.restart.busy())
        return real(self, result)

    monkeypatch.setattr(SW.AN.Announcer, "on_swap", on_swap)
    SW.hot_swap(shim)
    assert seen and seen[0], "idle in the moment before the announcement"
    a = RS.AN.of(shim)
    for t in (a.quiet, a.cap):
        t.cancel()
    a.quiet = a.cap = None
    assert shim.restart.busy() == "", "and free again after it"


def test_a_failed_swap_does_not_hold_the_restart_back_for_ever(tmp_path, monkeypatch):
    shim = _shim(tmp_path)
    monkeypatch.setattr(SW, "_switch", lambda *_a: (None, {"ok": False, "code": "x"}))
    SW.hot_swap(shim)
    assert shim.restart.busy() == ""


def test_a_refusal_without_a_worker_reaches_the_record(tmp_path):
    """The worker was drained for the exec that then failed: doctor must still hear why."""
    shim = _shim(tmp_path)
    (tmp_path / "m.py").write_text("1")
    worker = type("W", (), {"src": ST.Source(tmp_path)})()
    ST.record_worker(shim, worker)
    [before] = ST.records(tmp_path)
    shim.worker = None
    shim.restart.refuse("the process could not be replaced (OSError)")
    [after] = ST.records(tmp_path)
    assert "OSError" in after["refused"] and after["stamp"] == before["stamp"]


def _worker(digest):
    return type("W", (), {"digest": digest})()


@pytest.fixture
def asked(monkeypatch):
    """How often the client was to be told of a changed tool list."""
    out = []
    monkeypatch.setattr(RS.AN.Announcer, "request", lambda self: out.append(1))
    monkeypatch.setattr(RS.AN.Announcer, "capability", lambda self: "honours")
    return out


def test_a_restart_called_off_after_the_drain_still_knows_what_the_client_was_told(
    tmp_path, monkeypatch, asked
):
    shim = _shim(tmp_path)
    r = shim.restart
    monkeypatch.setattr(RS.RT, "retire", lambda s, old: s.retiring.remove(old))
    monkeypatch.setattr(RS.os, "execve", lambda *_a: pytest.fail("the code changed since"))
    shim.worker, r.wanted = _worker("told"), True
    RS.new_worker(shim, shim.worker)
    r.replace("another stamp")
    assert shim.worker is None and r.state()["digest"] == "told", "a later restart hands it on"
    RS.new_worker(shim, _worker("told"))
    assert asked == [], "the same tools: nothing to say"
    RS.new_worker(shim, _worker("new"))
    assert asked == [1], "other tools, and the client hears of it"


def test_a_worker_that_died_before_the_restart_is_remembered(tmp_path, asked):
    shim = _shim(tmp_path)
    RS.new_worker(shim, _worker("told"))
    shim.worker = None  # it crashed: nobody can be asked for its digest any more
    state = shim.restart.state()
    assert state["digest"] == "told"
    for digest, count in (("told", 0), ("new", 1)):
        after = _shim(tmp_path)
        after.restart.adopt(state)
        RS.new_worker(after, _worker(digest))
        assert len(asked) == count


def test_a_connection_that_never_had_a_worker_hands_that_on(tmp_path, asked):
    state = json.loads(RS.dumps(_shim(tmp_path).restart.state()))
    assert state["digest"] is None
    after = _shim(tmp_path)
    after.restart.adopt(state)
    RS.new_worker(after, _worker("a"))
    assert asked == [], "its first worker is no change, restarted or not"
    RS.new_worker(after, _worker("b"))
    assert asked == [1]


def test_the_first_worker_of_a_connection_is_no_change_and_a_swap_tells_for_itself(tmp_path, asked):
    shim = _shim(tmp_path)
    RS.new_worker(shim, _worker("a"))
    assert asked == [], "the client was told nothing before"
    RS.new_worker(shim, _worker("b"), swapped=True)
    assert asked == [], "`hot_swap` announces its own change, once"
    assert shim.restart.state()["digest"] == "b"


def test_no_thread_for_the_early_worker_does_not_end_the_connection(
    tmp_path, pipe, monkeypatch, capfd
):
    old = _shim(tmp_path)
    RS.new_worker(old, _worker("told"))
    shim = _shim(tmp_path)

    class NoThread(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(RS.threading, "Thread", NoThread)
    stdin = os.fdopen(os.dup(pipe[0]))
    try:
        got = RS.start(shim, old.restart.state(), stdin, io.StringIO())
    finally:
        stdin.close()
    assert got is shim.restart.input is not None
    assert "the next call starts one" in capfd.readouterr().err


def test_the_early_worker_starts_when_everything_it_may_need_is_there(tmp_path, pipe, monkeypatch):
    """It looks at the shim's code and may announce at once: with no input armed its request was
    refused as "off" and never made again, with no output its announcement was lost."""
    old = _shim(tmp_path)
    RS.new_worker(old, _worker("told"))
    state = {**old.restart.state(), "form": RS.FORM}
    shim = _shim(tmp_path)
    monkeypatch.setattr(ST, "own_scan", lambda _root: {"changed since": (1, 1)})
    out, seen = io.StringIO(), []

    def ensure_worker():
        seen.append((shim.out is out, shim.restart.input is not None))
        RS.new_worker(shim, type("W", (), {"digest": "told"})())

    monkeypatch.setattr(shim, "ensure_worker", ensure_worker)

    class AtOnce(threading.Thread):
        def start(self):
            self.run()

    monkeypatch.setattr(RS.threading, "Thread", AtOnce)
    stdin = os.fdopen(os.dup(pipe[0]))
    try:
        got = RS.start(shim, state, stdin, out)
    finally:
        stdin.close()
    assert seen == [(True, True)]
    assert got is shim.restart.input and shim.restart.wanted, "the request is kept"


@pytest.mark.parametrize("where", ["start_try", "busy", "replace"])
def test_an_error_in_the_restart_never_ends_the_connection(tmp_path, pipe, monkeypatch, where):
    """No thread to be had, for one: the reader must go on as if no restart had been asked for."""
    shim = _shim(tmp_path)
    r = shim.restart
    monkeypatch.setattr(ST, "own_scan", lambda _root: {"new": (1, 1)})
    if where != "start_try":
        r.proved = ST.stamp({"new": (1, 1)})

    def fail(*_a):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(r, where, fail)
    r.wanted = True
    r.input = LineInput(pipe[0], r.idle)
    os.write(pipe[1], b"next\n")
    assert r.input.readline(100) == "next\n"
    assert not r.wanted and "RuntimeError" in r.refused


def test_a_reason_is_gone_once_a_try_succeeds(tmp_path, monkeypatch):
    shim = _shim(tmp_path)
    r = shim.restart
    monkeypatch.setattr(r, "_try", lambda _now: "the new shim stopped with SyntaxError")
    r.try_new("a")
    assert "SyntaxError" in r.refused and r.proved == ""
    monkeypatch.setattr(r, "_try", lambda _now: "")
    r.try_new("b")
    assert r.proved == "b" and r.refused == ""


@pytest.mark.parametrize("hours", [-1, 1])
def test_a_file_just_written_is_not_settled_whatever_time_it_carries(tmp_path, hours):
    """An archive or a copy may set the modification time; the time of the change is the kernel's."""
    (tmp_path / "mcpshim").mkdir()
    path = tmp_path / "mcpshim" / "shim.py"
    path.write_text("S = 1")
    then = time.time() + hours * 3600
    os.utime(path, (then, then))
    assert not ST.own_settled(tmp_path)


def test_a_file_time_in_the_future_does_not_put_the_restart_off_for_ever(tmp_path, monkeypatch):
    (tmp_path / "mcpshim").mkdir()
    (tmp_path / "mcpshim" / "shim.py").write_text("S = 1")
    assert not ST.own_settled(tmp_path)
    now = time.time_ns()
    monkeypatch.setattr(ST.time, "time_ns", lambda: now + 2 * ST.SETTLE_NS)
    assert ST.own_settled(tmp_path)
    monkeypatch.setattr(ST.time, "time_ns", lambda: now - 10 * ST.SETTLE_NS)
    assert ST.own_settled(tmp_path), "the clock was set back"
    assert ST.own_settled(tmp_path / "missing")


def test_a_check_that_starts_as_the_client_leaves_is_ended_too(tmp_path):
    shim = _shim(tmp_path)
    r = shim.restart
    r.launch = [sys.executable, "-c", "import time; time.sleep(300)"]
    r.close()
    started = time.monotonic()
    r.try_new("x")
    assert time.monotonic() - started < 10 and r.proved == ""
    r.close()  # and again does no harm


def test_a_version_that_failed_for_good_is_not_asked_for_again(tmp_path, monkeypatch, capfd):
    """With the worker swap off the shim looks at its code again and again: one refusal is enough."""
    shim = _shim(tmp_path, restart_max=2)
    r = shim.restart
    r.input = type("In", (), {"wake": lambda self: None})()
    code = {"new": (1, 1)}
    monkeypatch.setattr(ST, "own_scan", lambda _root: dict(code))
    monkeypatch.setattr(r, "_try", lambda _now: "the new shim stopped with SyntaxError")
    for _ in range(5):
        ST.note_own(shim)
        for _ in range(20):
            if r.idle() is None:
                break
            r.trying and r.trying.join(5)
    err = capfd.readouterr().err
    assert err.count("the old shim keeps serving") == 1 and err.count("SyntaxError") == 3
    code["new"] = (2, 2)
    ST.note_own(shim)
    assert r.wanted, "another version is another matter"


def test_an_undisturbed_start_finds_nothing_changed():
    """Or `auto` would restart for ever."""
    code = "import ddflow.mcpshim as m; from ddflow.mcpshim import stale as s; print(m.BEFORE != {}, m.STARTED_ON == s.own_scan(s.package_root()))"
    for args in (["-c", code], ["-P", "-c", code]):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        out = subprocess.run(
            [sys.executable, *args], capture_output=True, text=True, cwd=ROOT, env=env, check=True
        )
        assert out.stdout.split() == ["True", "True"]


def test_auto_on_a_system_that_cannot_says_so_once_and_promises_nothing(
    tmp_path, monkeypatch, capfd
):
    monkeypatch.setattr(RS, "in_place", lambda: False)
    shim = _shim(tmp_path)
    RS.start(shim, None, sys.stdin, sys.stdout)
    monkeypatch.setattr(ST, "own_scan", lambda _root: {"new": (1, 1)})
    for _ in range(4):
        assert ST.note_own(shim)
    err = capfd.readouterr().err
    assert err.count("ddflow-mcp-shim:") == 1 and KEPT in err and "restarts itself" not in err
    (tmp_path / "m.py").write_text("1")
    ST.record_worker(shim, type("W", (), {"src": ST.Source(tmp_path)})())
    assert "in place" in ST.records(tmp_path)[0]["refused"], "and doctor hears why"


def test_the_record_is_written_by_one_thread_at_a_time(tmp_path, monkeypatch):
    """A swap registers its worker while the reader says why no restart was done."""
    shim = _shim(tmp_path)
    (tmp_path / "m.py").write_text("1")
    worker = type("W", (), {"src": ST.Source(tmp_path)})()
    inside, most, last = [], [], []

    def record(_repo, _root, _files, _swap, _own, refused):
        inside.append(1)
        most.append(len(inside))
        time.sleep(0.05)
        last.append(refused)
        inside.pop()

    monkeypatch.setattr(ST, "record", record)
    threads = [threading.Thread(target=ST.record_worker, args=(shim, worker)) for _ in range(4)]
    for t in threads:
        t.start()
    shim.restart.refuse("a reason")
    for t in threads:
        t.join(10)
    assert max(most) == 1 and last[-1] == "a reason", "what is written last is what is true last"
