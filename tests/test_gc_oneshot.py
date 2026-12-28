"""A short command neither collects nor tears down the log it is about to throw away
(PP-gc-oneshot): with millions of live objects both cost seconds and free nothing anyone needs.

Counted, not timed. The rest pins what skipping the interpreter's shutdown must not cost: the
output, the exit code, the events, the locks, the index, temporary files, background work.
"""

from __future__ import annotations

import argparse
import contextlib
import gc
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import weakref
from pathlib import Path

import pytest
from _cli_helpers import run_setup

from ddflow.adapters import indexdb
from ddflow.infra.log import EventLog

ROOT = Path(__file__).resolve().parents[1]

#: Runs `ddflow ARGV` as the installed script does (`sys.exit(main())`, the words in sys.argv)
#: and reports on descriptor 3 what an exit left or did. BEFORE runs first, in the same process.
SCRIPT = """
import gc, io, json, os, sys
said = {"collected": 0, "how": "shutdown", "open": [], "fsync": 0, "order": []}
def tell():
    os.write(int(os.environ["REPORT_FD"]), json.dumps(said).encode())
real_exit, real_sync = os._exit, os.fsync
def fsync(fd):
    said["order"].append("fsync"); return real_sync(fd)
def leave(code):
    said["how"] = "direct"; said["order"].append("exit"); said["code"] = code
    for o in gc.get_objects():
        if isinstance(o, (io.TextIOWrapper, io.BufferedWriter, io.BufferedRandom)):
            if not o.closed and o.writable() and o.fileno() > 2:
                said["open"].append(str(o.name))
    tell(); real_exit(code)
os._exit, os.fsync = leave, fsync
def collected(phase, info):
    said["collected"] += phase == "stop" and LOADED[0]
LOADED = [False]
gc.callbacks.append(collected)
gc.set_threshold(50, 1, 1)  # a small log still gives the collector reason to run
from ddflow.core import model
real_fold = model.fold
def fold(*a, **k):
    st = real_fold(*a, **k); LOADED[0] = True; return st
model.fold = fold
import atexit
atexit.register(lambda: said["order"].append("atexit"))
exec(os.environ.get("BEFORE", ""))
from ddflow.surfaces.startup import main
try:
    code = main()
except SystemExit as exc:
    code = exc.code
said["how"], said["code"], said["on"] = "shutdown", code, gc.isenabled()
tell()
sys.exit(code)
"""


def _run(repo: Path, *argv: str, before: str = "", stdin: str = "", **kw):
    """(completed process, report) of one ddflow process standing in ``repo``."""
    r, w = os.pipe()
    env = {
        **os.environ, "PYTHONPATH": str(ROOT), "DDFLOW_AGENT": "me", "BEFORE": before,
        "REPORT_FD": str(w),
    }  # fmt: skip
    kw = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, **kw}
    p = subprocess.run(
        [sys.executable, "-c", SCRIPT, "--repo", str(repo), *argv],
        text=True, cwd=repo, env=env, input=stdin, pass_fds=(w,), timeout=300, **kw,
    )  # fmt: skip
    os.close(w)
    with os.fdopen(r) as fh:
        said = fh.read()
    return p, json.loads(said) if said else {}


@pytest.fixture
def proj(repo):
    run_setup(
        repo,
        ["init"],
        ["phase", "add", "P1", "--title", "one"],
        ["task", "add", "T1", "--phase", "P1", "--title", "T1", "--globs", "a.py"],
        ["session", "start", "--model", "claude-opus"],
    )
    return repo


SHORT = [
    ("show", "T1"), ("list", "task"), ("next",), ("status",), ("brief",), ("search", "one"),
    ("recall", "one"), ("similar", "one"), ("bug", "search", "one"),
    ("phase", "list"), ("plan", "request", "one"), ("coordinator-report",),
    ("gate", "status", "T1"), ("session", "list"), ("approvals", "list"),
    ("session", "prompt", "--text", "do it"), ("session", "note", "--text", "seen"),
    ("approvals", "question", "which?"), ("update", "T1", "--title", "new"),
    ("gate", "record", "T1", "research", "--outcome", "unavailable", "--reason", "x"),
    ("task", "add", "T2", "--title", "T2", "--globs", "b.py"), ("heartbeat",),
]  # fmt: skip
WRITES = {"prompt", "note", "question", "update", "record", "add"}


def _plain(text: str, repo: Path) -> str:
    """``text`` without what differs between two runs: the project's path, ids, numbers, times."""
    text = text.replace(str(repo), "REPO")
    return re.sub(r"\bQ?[0-9a-f]{8,}\b|\d+", "#", text)


def _files(repo: Path) -> list[str]:
    """Every file a command could leave, one entry each, named as `_plain` names it."""
    return sorted(
        _plain(str(p.relative_to(repo)), repo)
        for p in repo.rglob("*")
        if p.is_file() and ".git/" not in str(p)
    )


@pytest.mark.parametrize("argv", SHORT, ids=" ".join)
def test_a_short_command_ends_as_before_only_sooner(proj, tmp_path, argv):
    """The same command on two copies of a project, one of them with the shutdown it had."""
    other = tmp_path / "copy" / proj.name  # the name is in the answers
    shutil.copytree(proj, other, symlinks=True)
    before = len(EventLog(proj).read_all())
    fast, said = _run(proj, *argv)
    usual = "from ddflow.surfaces import oneshot; oneshot.begin = lambda *a: None"
    slow, was = _run(other, *argv, before=usual)
    assert (said["how"], was["how"]) == ("direct", "shutdown"), fast.stderr + slow.stderr
    assert said["collected"] == 0 < was["collected"], "the collector walked the loaded log"
    assert said["open"] == [], "a file was still open for writing"
    assert fast.returncode == slow.returncode == (said["code"] or 0)
    assert _plain(fast.stdout, proj) == _plain(slow.stdout, other)
    assert _plain(fast.stderr, proj) == _plain(slow.stderr, other)
    assert _files(proj) == _files(other)
    if WRITES & set(argv[:2]):
        wrote = EventLog(proj).read_all()[before:]
        assert wrote and len(wrote) == len(EventLog(other).read_all()) - before
        # on disk before the process went, and the exit handlers ran in between
        assert said["order"][-2:] == ["atexit", "exit"] and "fsync" in said["order"]
    EventLog(proj, "next", lock_timeout_s=2).append("session.note", "s", {"text": "lock is free"})


def test_a_long_answer_reaches_a_pipe_and_a_file_whole(proj, tmp_path):
    """Block-buffered output, more than a pipe holds, ends with its last line."""
    for i in range(3):
        EventLog(proj, "me").append(
            "task.added", f"BIG{i}", {"title": "t", "parent": "P1", "body": "word " * 40000}
        )
    piped, said = _run(proj, "--json", "show", "BIG1")
    assert said["how"] == "direct" and json.loads(piped.stdout)["body"].count("word") == 40000
    with (tmp_path / "out").open("w") as fh:
        _run(proj, "--json", "show", "BIG1", stdout=fh)
    assert (tmp_path / "out").read_text() == piped.stdout


@pytest.mark.parametrize(
    ("argv", "code"),
    [(("show", "NONE"), 1), (("next", "--phase", "NONE"), None), (("heartbeat",), 2)],
    ids=["failed", "nothing-ready", "nothing-held"],
)
def test_the_exit_code_is_the_commands(proj, argv, code):
    p, said = _run(proj, *argv)
    assert said["how"] == "direct" and p.returncode == said["code"] != 0
    assert code is None or p.returncode == code


def test_a_closed_reader_still_ends_it_quietly(proj):
    r, w = os.pipe()
    os.close(r)
    p, _said = _run(proj, "list", "task", stdout=w)
    os.close(w)
    assert (p.returncode, p.stderr) == (141, "")


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="no /dev/full on this host")
def test_an_answer_that_could_not_be_written_is_not_a_success(proj):
    """The disk is full: the same failing exit as with the shutdown it had."""
    usual = "from ddflow.surfaces import oneshot; oneshot.begin = lambda *a: None"
    codes = []
    for before in ("", usual):
        with open("/dev/full", "w") as full:
            codes.append(_run(proj, "next", before=before, stdout=full)[0].returncode)
    assert codes[0] == codes[1] != 0


def test_a_bug_in_the_command_is_reported_as_before(proj):
    crash = (
        "from ddflow.surfaces import cli\n"
        "def boom(*a, **k): raise RuntimeError('boom')\n"
        "cli.scope_of = boom"
    )
    p, said = _run(proj, "next", before=crash)
    assert not said and p.returncode == 1 and "RuntimeError: boom" in p.stderr


DOUBTS = {
    "a thread that must finish": (  # it works on until the command is over, however long it took
        "import threading, time, pathlib\n"
        "from ddflow.surfaces import oneshot\n"
        "OVER, real = threading.Event(), oneshot.leave\n"
        "oneshot.leave = lambda code: (OVER.set(), real(code))\n"
        "work = lambda: (OVER.wait(), time.sleep(1), pathlib.Path('done').write_text('x'))\n"
        "threading.Thread(target=work).start()"
    ),
    "a thread an exit handler starts": (
        "import atexit, threading, time\n"
        "atexit.register(lambda: threading.Thread(target=time.sleep, args=(2,)).start())"
    ),
    "output that cannot be flushed": (
        "import sys\n"
        "class Bad:\n"
        "    def __getattr__(self, n): return getattr(sys.__stderr__, n)\n"
        "    def flush(self): raise OSError('no')\n"
        "sys.stderr = Bad()"
    ),
}


@pytest.mark.parametrize("doubt", DOUBTS)
def test_any_doubt_leaves_the_shutdown_to_the_interpreter(proj, doubt):
    _p, said = _run(proj, "next", before=DOUBTS[doubt])
    assert said["how"] == "shutdown" and said["on"] is True, "the collector stayed off"
    if "must finish" in doubt:
        assert (proj / "done").read_text() == "x"


def test_temporary_directories_are_removed_and_children_live_on(proj, tmp_path):
    """What an exit handler removes is removed; a detached child is not ended with its parent."""
    before = (
        "import subprocess, sys, tempfile\n"
        f"KEEP = tempfile.TemporaryDirectory(dir={str(tmp_path)!r}, prefix='kept-')\n"
        "CHILD = subprocess.Popen([sys.executable, '-c', 'import time, pathlib; time.sleep(4); "
        'pathlib.Path("child").write_text("x")\'], start_new_session=True, '
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
    )
    p, said = _run(proj, "next", before=before)
    assert said["how"] == "direct", p.stderr
    assert not list(tmp_path.glob("kept-*"))
    from _wait import scaled, wait_until

    wait_until((proj / "child").exists, scaled(30))


@pytest.mark.parametrize(
    "argv",
    [("wait", "--item", "T1", "--timeout", "1"), ("gate", "run", "T1", "unit_tests"),
     ("doctor",), ("lanes",), ("--version",)],
    ids=" ".join,
)  # fmt: skip
def test_other_commands_keep_the_collector_and_the_shutdown(proj, argv):
    _p, said = _run(proj, *argv)
    assert said["how"] == "shutdown" and said["on"] is True


def test_the_prompt_hook_is_short_and_other_hooks_are_not(proj):
    payload = json.dumps({"session_id": "s1", "prompt": "do it", "cwd": str(proj)})
    hook = ("hooks", "run", "prompt", "--harness", "claude")
    p, said = _run(proj, *hook, stdin=payload)
    assert (p.returncode, said["how"], said["collected"]) == (0, "direct", 0)
    assert any(e.data.get("text") == "do it" for e in EventLog(proj).read_all())
    stop = ("hooks", "run", "stop", "--harness", "claude")
    assert _run(proj, *stop, stdin=json.dumps({"session_id": "s1"}))[1]["how"] == "shutdown"


def test_a_caller_in_this_process_is_never_ended(proj, monkeypatch, capsys):
    """`main([...])`, as an embedding program, the MCP server and the suite call it."""
    from ddflow.surfaces import startup

    monkeypatch.setattr(os, "_exit", lambda code: pytest.fail("the process was ended"))
    assert startup.main(["--repo", str(proj), "next"]) == 0
    assert gc.isenabled() and "T1" in capsys.readouterr().out


def _options(parser, path=()):
    """(command path, its option names) of every command below ``parser``."""
    yield path, {o for a in parser._actions for o in a.option_strings}
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            for name, sub in a.choices.items():
                yield from _options(sub, (*path, name))


def test_no_short_command_has_an_option_that_keeps_it_running():
    """`lanes --watch` redraws until it is interrupted: with the collector off it only grows."""
    from ddflow.surfaces import oneshot
    from ddflow.surfaces.cli import build_parser

    stays = {"--watch", "--follow", "--attach", "--wait", "--detach", "--timeout", "--interval"}
    every = dict(_options(build_parser()))
    assert {p: every[p] & stays for p in oneshot.SHORT if every[p] & stays} == {}
    assert "--watch" in every[("lanes",)]  # the words are the ones the parser uses


def test_every_short_command_is_run_here():
    from ddflow.surfaces import oneshot

    assert [p for p in oneshot.SHORT if not any(a[: len(p)] == p for a in SHORT)] == []


def test_an_open_index_is_closed_and_leaves_no_write_ahead_log(proj):
    """What the interpreter's shutdown did for a connection nobody closed."""
    index = proj / ".ddflow" / "index.db-test"
    before = (
        "from ddflow.adapters import indexdb\n"
        f"CON = indexdb.DEFAULT.connect({str(index)!r})\n"
        "CON.execute('create table t(x)'); CON.execute('insert into t values (7)')"
    )
    p, said = _run(proj, "next", before=before)
    assert said["how"] == "direct", p.stderr
    assert sorted(f.name for f in index.parent.glob("index.db-test*")) == [index.name]
    with contextlib.closing(sqlite3.connect(index)) as con:
        assert con.execute("select x from t").fetchall() == [(7,)]


def test_only_the_open_connections_are_kept_track_of(tmp_path):
    """Each by itself (a connection is hashed by identity), and none is kept alive: as for any
    sqlite3 connection nobody closed, the collector frees it."""
    kept = indexdb.DEFAULT.connect(tmp_path / "a.db")
    dropped = indexdb.DEFAULT.connect(tmp_path / "a.db")
    both = hash(kept) != hash(dropped) and kept in indexdb._OPEN and dropped in indexdb._OPEN
    assert both
    gone = weakref.ref(dropped)
    del dropped
    gc.collect()
    assert gone() is None
    indexdb.close_all()
    assert not indexdb.running(kept)


def test_what_an_exit_handler_says_is_not_lost(proj):
    before = "import atexit; atexit.register(lambda: print('last words'))"
    p, said = _run(proj, "next", before=before)
    assert said["how"] == "direct" and p.stdout.endswith("last words\n")
