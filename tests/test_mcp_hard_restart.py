"""SU-hard-restart: the shim replaces itself with its new code under a live stdio connection.

Own shims and a scripted client only (`hard_restart_support`). The parts: `test_mcp_hard_restart_parts.py`.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest
from hard_restart_support import (
    DONE,
    HEADS,
    INIT,
    KEPT,
    LONG_ENOUGH,
    NEW_PING,
    OLD_PING,
    draining,
    gone,
)

from ddflow.mcpshim import restart as RS
from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import stale as ST

pytest_plugins = ("hard_restart_support",)
pytestmark = pytest.mark.skipif(os.name != "posix", reason="a process is replaced in place")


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
    c.asks()
    held = c.send("tools/call", hold=str(go))
    time.sleep(LONG_ENOUGH)
    ping = c.send("ping")
    assert c.recv(timeout=5)["id"] == ping, "the shim must not stand still while it waits"
    assert DONE not in c.err.read_text()
    go.write_text("")
    assert "pid" in c.recv()["result"], held
    c.said(DONE)


def test_requests_that_wait_in_the_pipe_during_the_replacement_are_answered(client, tmp_path):
    c, go = draining(client, tmp_path)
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
    c, go = draining(client, tmp_path)
    path = c.pkg / "mcpshim" / "wire.py"
    path.write_bytes(path.read_bytes())
    written = time.monotonic()
    go.write_text("")
    c.said(DONE)
    assert time.monotonic() - written > 0.8 * ST.SETTLE_NS / 1e9
    assert c.call("ping") == {"new": True}


def test_code_that_changed_after_its_check_is_not_started(client, tmp_path):
    c, go = draining(client, tmp_path, RS.AUTO)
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
    c.asks()
    c.call()
    time.sleep(LONG_ENOUGH)
    assert c.call("ping") == {} and "hard restart" not in c.err.read_text()
    assert SH.DEFAULTS["hard_restart"] == RS.OFF


def test_on_upgrade_restarts_only_when_asked(client):
    c = client(RS.ON_UPGRADE)
    c.call()
    c.new_code()
    c.call()
    time.sleep(LONG_ENOUGH)
    assert c.call("ping") == {}, "a change alone restarts nothing"
    c.asks()
    c.call()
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
    c.asks()
    c.call()
    time.sleep(LONG_ENOUGH)
    assert c.call()["pid"] == pid
    assert "hard restart" not in c.err.read_text()


def test_a_change_that_was_taken_back_restarts_nothing(client, tmp_path):
    """It was wanted, a running call held it back, and then there was no reason left."""
    c, go = client(stale_swap=0), tmp_path / "go"
    c.call()
    c.new_code()
    held = c.send("tools/call", hold=str(go))
    time.sleep(LONG_ENOUGH)
    c.new_code(NEW_PING, OLD_PING)
    time.sleep(LONG_ENOUGH)
    go.write_text("")
    assert c.recv()["id"] == held
    time.sleep(LONG_ENOUGH)
    assert c.call("ping") == {} and DONE not in c.err.read_text()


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
    assert gone(int(pid.read_text()))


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


def test_only_a_shim_on_trial_answers_the_check(client):
    c = client(RS.OFF)
    assert "pid" in c.call(RS.CHECK), "an ordinary client's request goes to the worker"
