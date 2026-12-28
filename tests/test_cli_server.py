"""The fork server behind `run_cli` (`_cli_server`) answers as ``python -m ddflow`` does."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import _cli_helpers as helpers
import _cli_server as server
import marked_ancestors_seam as seam
import pytest
from _templates import installed_project
from _wait import wait_until

TESTS = Path(__file__).resolve().parent
PACKAGE_PARENT = str(TESTS.parent)

#: One command per verb family, plus the ways a command can end.
SMOKE = (
    ["--version"],
    ["--help"],
    ["status"],
    ["next"],
    ["brief"],
    ["list", "task"],
    ["show", "T1"],
    ["show", "nope"],
    ["gate", "status", "T1"],
    ["bug", "search", "nothing"],
    ["phase", "list"],
    ["session", "list"],
    ["approvals", "list"],
    ["config", "lease.grace_s"],
    ["rule", "list"],
    ["lesson", "search", "nothing"],
    ["search", "title"],
    ["recall", "title"],
    ["--json", "status"],
    ["doctor"],
    ["not-a-command"],
    ["claim"],
)

#: What a child sees of its own start, with the CLI loaded: the server loads it before the fork,
#: and what an import holds (a descriptor of /dev/urandom on 3.14) a process of its own holds too.
PROBE = """
import json, os, signal, sys, tempfile, warnings
import ddflow.surfaces.cli, ddflow.surfaces.oneshot, ddflow.surfaces.startup
mask = os.umask(0); os.umask(mask)
streams = [sys.stdin, sys.stdout, sys.stderr]
print(json.dumps({
    "argv": sys.argv, "cwd": os.getcwd(), "env": dict(os.environ), "path": sys.path,
    "tmp": tempfile.gettempdir(), "umask": mask, "flags": list(sys.flags),
    "streams": [[s.encoding, s.errors, s.line_buffering, s.mode, s.fileno()] for s in streams],
    "signals": [str(signal.getsignal(n)).split(" at ")[0]
                for n in (signal.SIGINT, signal.SIGTERM, signal.SIGCHLD, signal.SIGPIPE)],
    "fds": sorted(int(n) for n in os.listdir("/proc/self/fd")),
    "names": sorted(globals()), "warnings": len(warnings.filters),
    "stdin": sys.stdin.read(),
}))
"""


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    where = tmp_path / "proj"
    installed_project(where, ["task", "add", "T1", "--title", "title"])
    return where


def child_env(**more: str) -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": seam.pythonpath(PACKAGE_PARENT), **more}


def both(
    args: list[str], cwd: Path, env: dict[str, str], stdin: str = ""
) -> tuple[subprocess.CompletedProcess, subprocess.CompletedProcess]:
    """A process of its own and a fork of the server, given the same."""
    real = subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, env=env, cwd=str(cwd),
        input=stdin, timeout=600,
    )  # fmt: skip
    forked = server.try_run(
        args, cwd=str(cwd), env=env, pythonpath=seam.pythonpath(PACKAGE_PARENT),
        stdin=stdin, timeout=600,
    )  # fmt: skip
    assert forked is not None, "the fork server did not take the call"
    return real, forked


def test_off_unless_asked_for(monkeypatch: pytest.MonkeyPatch, proj: Path) -> None:
    monkeypatch.delenv(server.ENABLE_ENV, raising=False)
    monkeypatch.setattr(server, "try_run", lambda *a, **k: pytest.fail("off by default"))
    assert helpers.run_cli(proj, "status")[0] == 0


def test_run_cli_uses_it_when_on_and_the_starts_are_counted(
    monkeypatch: pytest.MonkeyPatch, proj: Path
) -> None:
    monkeypatch.setenv(server.ENABLE_ENV, "1")
    real_run = subprocess.run
    said = helpers.count_starts(monkeypatch)

    def refuse(cmd, **kwargs):
        assert cmd[0] != sys.executable, f"a process was started: {cmd}"
        return real_run(cmd, **kwargs)

    server.try_run(
        ["-m", "ddflow", "--version"],
        cwd=str(proj),
        env=child_env(),
        pythonpath=seam.pythonpath(PACKAGE_PARENT),
        stdin=None,
        timeout=600,
    )  # fmt: skip -- the server is a process: start it first
    monkeypatch.setattr(subprocess, "run", refuse)
    assert helpers.run_cli(proj, "show", "T1")[0] == 0
    assert [c for c, _, _ in helpers.run_cli_each(proj, [["status"], ["next"]])] == [0, 0]
    assert said == ["show T1", "status; next"]


def no_host_units(where: Path) -> dict[str, str]:
    """A child's environment whose `systemctl` lists no unit. `doctor` reports the suite scopes
    the HOST has loaded, which come and go between the two runs compared."""
    stub = where / "bin" / "systemctl"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    return child_env(PATH=os.pathsep.join((str(stub.parent), os.environ["PATH"])))


@pytest.mark.parametrize("argv", SMOKE, ids=" ".join)
def test_each_verb_family_answers_alike(proj: Path, tmp_path: Path, argv: list[str]) -> None:
    words = ["-m", "ddflow", "--repo", str(proj), *argv]
    real, forked = both(words, proj, no_host_units(tmp_path))
    assert forked.returncode == real.returncode
    assert forked.stdout == real.stdout
    assert forked.stderr == real.stderr


def test_a_child_starts_as_a_new_interpreter_does(tmp_path: Path) -> None:
    mine = tmp_path / "tmp"
    mine.mkdir()
    env = child_env(TMPDIR=str(mine), DDFLOW_PROBE="é")
    env.pop("HOME")
    old = os.umask(0o027)
    try:
        real, forked = both(["-c", PROBE, "a", "b c"], tmp_path, env, stdin="line one\nzwölf\n")
    finally:
        os.umask(old)
    assert (real.returncode, forked.returncode) == (0, 0), real.stderr + forked.stderr
    assert json.loads(forked.stdout) == json.loads(real.stdout)


def test_the_environment_is_replaced_not_added_to(proj: Path, tmp_path: Path) -> None:
    show = "import os; print(os.environ.get('DDFLOW_PROBE'))"
    assert both(["-c", show], tmp_path, child_env(DDFLOW_PROBE="1"))[1].stdout == "1\n"
    assert both(["-c", show], tmp_path, child_env())[1].stdout == "None\n"


@pytest.mark.parametrize(
    "code",
    [
        "raise SystemExit(7)",
        "raise SystemExit('said')",
        "import sys; sys.stdout.write('unflushed'); raise SystemExit(3)",
        "import sys, atexit; atexit.register(print, 'at exit'); sys.stdout.write('first ')",
        "import os; print('lost'); os._exit(5)",
        "import os, signal; os.kill(os.getpid(), signal.SIGKILL)",
        "import os; os.write(1, b'a\\r\\nb\\rc')",
        "import subprocess, sys; print('a'); subprocess.run([sys.executable, '-c', 'print(2)'])",
    ],
)
def test_ends_alike(tmp_path: Path, code: str) -> None:
    real, forked = both(["-c", code], tmp_path, child_env())
    assert (forked.returncode, forked.stdout, forked.stderr) == (
        real.returncode,
        real.stdout,
        real.stderr,
    )


def test_an_uncaught_error_exits_1_and_says_it(tmp_path: Path) -> None:
    real, forked = both(["-c", "raise ValueError('boom')"], tmp_path, child_env())
    assert forked.returncode == real.returncode == 1
    assert forked.stderr.endswith("ValueError: boom\n") and real.stderr.endswith("boom\n")


def test_a_hang_is_killed_with_its_children(tmp_path: Path) -> None:
    note = tmp_path / "pid"
    code = (
        "import subprocess, sys, time, pathlib\n"
        "p = subprocess.Popen(['sleep', '600'])\n"
        f"pathlib.Path({str(note)!r}).write_text(str(p.pid))\n"
        "print('began', flush=True)\n"
        "time.sleep(600)\n"
    )
    # Long enough to reach the sleep on a loaded host; the child would sleep ten minutes.
    limit = 5 * helpers.slow_factor()
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        server.try_run(
            ["-c", code], cwd=str(tmp_path), env=child_env(),
            pythonpath=seam.pythonpath(PACKAGE_PARENT), stdin=None, timeout=limit,
        )  # fmt: skip
    assert caught.value.stdout == b"began\n"
    wait_until(lambda: _gone(int(note.read_text())), what="the grandchild's end")


def _gone(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return True


def test_calls_from_threads_keep_their_own_answers(tmp_path: Path) -> None:
    got: dict[int, str] = {}

    def call(n: int) -> None:
        got[n] = server.try_run(
            ["-c", f"print({n})"], cwd=str(tmp_path), env=child_env(),
            pythonpath=seam.pythonpath(PACKAGE_PARENT), stdin=None, timeout=600,
        ).stdout  # fmt: skip

    threads = [threading.Thread(target=call, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert got == {n: f"{n}\n" for n in range(8)}


@pytest.mark.parametrize(
    ("args", "change"),
    [
        (["-V"], {}),
        (["-m", "ddflow", "--version"], {"PYTHONPATH": "/nowhere"}),
    ],
)
def test_what_a_fork_would_not_do_alike_is_left_to_a_process(
    tmp_path: Path, args: list[str], change: dict[str, str]
) -> None:
    ours = seam.pythonpath(PACKAGE_PARENT)
    env = {**child_env(), **change}
    assert server.try_run(
        args, cwd=str(tmp_path), env=env, pythonpath=ours, stdin=None, timeout=60
    ) is None  # fmt: skip


@pytest.mark.parametrize("name", ["ddflow", "ddflow.py"])
def test_a_ddflow_in_the_working_directory_is_left_to_a_process(tmp_path: Path, name: str) -> None:
    (tmp_path / name).touch()
    assert server.try_run(
        ["-m", "ddflow"], cwd=str(tmp_path), env=child_env(),
        pythonpath=seam.pythonpath(PACKAGE_PARENT), stdin=None, timeout=60,
    ) is None  # fmt: skip


def test_the_server_ends_with_its_caller(tmp_path: Path) -> None:
    server.try_run(
        ["-c", "pass"], cwd=str(tmp_path), env=child_env(),
        pythonpath=seam.pythonpath(PACKAGE_PARENT), stdin=None, timeout=600,
    )  # fmt: skip
    procs = [proc for proc, _ in server._servers.values()]
    server.stop()
    assert procs and [p.returncode for p in procs] == [0] * len(procs)


def test_run_ddflow_takes_the_callers_environment(
    monkeypatch: pytest.MonkeyPatch, proj: Path
) -> None:
    monkeypatch.setenv(server.ENABLE_ENV, "1")
    env = child_env()
    done = helpers.run_ddflow(proj, env, ["--repo", proj, "show", "T1"])
    assert done.returncode == 0 and "title" in done.stdout, done.stderr


@pytest.mark.parametrize(
    "name", ["test_gc_oneshot.py", "test_hook_core.py", "test_pty_frames.py", "test_signals.py"]
)
def test_files_about_the_process_keep_real_ones(name: str) -> None:
    assert server.real_process_file(name)
    assert not server.real_process_file("test_view_search.py")


@pytest.mark.parametrize(
    "change",
    [
        {"PYTHONIOENCODING": "ascii:strict"},
        {"PYTHONIOENCODING": "ascii:backslashreplace"},
        {"LC_ALL": "C"},
    ],
    ids=str,
)
def test_the_streams_are_those_of_the_jobs_environment(
    tmp_path: Path, change: dict[str, str]
) -> None:
    code = "import sys; print(sys.stdout.encoding, sys.stdout.errors, flush=True); print('é')"
    real, forked = both(["-c", code], tmp_path, child_env(**change))
    assert (forked.returncode, forked.stdout) == (real.returncode, real.stdout)


def test_stdin_is_written_in_the_locales_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.locale, "getpreferredencoding", lambda *_: "latin-1")
    assert server._encoded("é") == b"\xe9"


@pytest.mark.real_process
def test_the_marker_keeps_real_processes() -> None:
    assert not server.enabled()


def test_without_the_marker() -> None:
    if os.environ.get("DDFLOW_TEST_EXPECT_ON"):
        assert server.enabled()


def test_the_marker_and_no_other_test_turns_it_off() -> None:
    """Run the two tests above with the server on, which only a run of their own can show."""
    wanted = ["the_marker_keeps", "without_the_marker"]
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", __file__,
         "-k", " or ".join(f"test_{name}" for name in wanted)],
        capture_output=True, text=True, cwd=str(TESTS.parent),
        env={**os.environ, server.ENABLE_ENV: "1", "DDFLOW_TEST_EXPECT_ON": "1"}, timeout=600,
    )  # fmt: skip
    assert done.returncode == 0 and "2 passed" in done.stdout, done.stdout + done.stderr


def test_a_dead_server_is_replaced(tmp_path: Path) -> None:
    def call() -> int:
        return server.try_run(
            ["-c", "raise SystemExit(4)"], cwd=str(tmp_path), env=child_env(),
            pythonpath=seam.pythonpath(PACKAGE_PARENT), stdin=None, timeout=600,
        ).returncode  # fmt: skip

    assert call() == 4
    for proc, _ in server._servers.values():
        proc.kill()
        proc.wait()
    assert call() == 4
